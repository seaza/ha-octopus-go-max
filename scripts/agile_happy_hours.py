#!/usr/bin/env python3
"""Bounded Happy Hour recommendation and guarded provider booking executor.

Battery inventory DP, thermal-store DP and shared-deadline EV allocation are
recomputed for every single/pair. This is bounded candidate search, not a global
joint optimum. Recommendations use a verified acknowledged production snapshot
and fresh live guards. The explicit executor can book/cancel provider events;
it never controls devices.
"""
from __future__ import annotations
import copy, json, math, os, sys, time, fcntl
from datetime import datetime, timezone, timedelta
from itertools import combinations
from urllib.request import Request, urlopen
from pathlib import Path
from zoneinfo import ZoneInfo
from agile_happy_hours_generation import load_booking_snapshot, revalidate_booking_snapshot
from agile_happy_hours_ev import allocate_ev_with_tail
from agile_happy_hours_tokens import (
    campaign_policy, token_cost, token_total, budget_affordable,
    reserve_value_per_token, legal_event, TokenPriceUnknown,
    price_offer, load_price_store, save_price_store, learned_tokens_per_hour,
    max_justified_tokens, weekend_key, AUTHENTICATED_QUOTE_SOURCE,
    OBSERVED_DEBIT_SOURCE, WORST_CASE_SOURCE,
)
TZ = ZoneInfo('Europe/London')
ACCOUNT = 'a_youraccount'
EVENT = f'event.octopus_energy_{ACCOUNT}_octoplus_power_up_events'
BALANCE = f'sensor.octopus_energy_{ACCOUNT}_octoplus_weekend_happy_hours'
BAD = {'unknown','unavailable','none','None',''}
RESCHEDULE_MIN_LEAD_SECONDS = 15*60
MAX_PLANNING_HORIZON_SECONDS = 120*3600


def ts(v):
    if isinstance(v, (float,int)): return float(v)
    if not v or str(v) in BAD: return 0.
    try:
        d = datetime.fromisoformat(str(v).replace('Z','+00:00'))
        return d.replace(tzinfo=TZ).timestamp() if d.tzinfo is None else d.timestamp()
    except ValueError: return 0.


def number(v, default=None):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (ValueError,TypeError): return default


def attr(states, eid): return states.get(eid,{}).get('attributes',{})
def value(states,eid,default=None): return number(states.get(eid,{}).get('state'),default)
def on(states,eid): return states.get(eid,{}).get('state') == 'on'
def stamp(t): return datetime.fromtimestamp(t,TZ).isoformat()
def label(e): return datetime.fromtimestamp(ts(e['start']),TZ).strftime('%a %H:%M') + '–' + datetime.fromtimestamp(ts(e['end']),TZ).strftime('%H:%M')


def rows_at(rows, start, end, key):
    total = 0.
    for r in rows:
        a,b = ts(r.get('start',r.get('valid_from'))),ts(r.get('end',r.get('valid_to')))
        if b>a:
            total += max(0,min(end,b)-max(start,a))/(b-a)*(number(r.get(key),0))
    return total


def rows_cover(rows, start, end):
    """Return true only when interval rows cover the complete requested span."""
    cursor=start
    intervals=sorted((ts(r.get('start',r.get('valid_from'))),
                      ts(r.get('end',r.get('valid_to')))) for r in rows or [])
    for a,b in intervals:
        if b<=cursor+1e-6:
            continue
        if a>cursor+1:
            return False
        cursor=max(cursor,b)
        if cursor>=end-1:
            return True
    return cursor>=end-1


def battery_telemetry_fresh(states, now):
    # SOC can stay unchanged while successful inverter reads continue.
    reported = ts(states.get("sensor.givtcp_your_inverter_serial_last_updated_time", {}).get("state"))
    return bool(reported and -60 <= now - reported <= 600)


def generation_ready(states):
    """A running successor does not invalidate an acknowledged signed dispatch."""
    try:
        load_booking_snapshot(states,time.time())
        return True
    except ValueError:
        return False


# Intelligent Go Max (User, 19 Nov 2026): book Happy Hours only in day-rate
# time. Never overlap the 23:30-05:30 UK cheap window or any planned/started
# Octopus intelligent dispatch (bonus) slot. Agile behaviour is unchanged.
IOG_TARIFF_ENTITY = 'input_select.energy_import_tariff'
IOG_GO_MAX = 'Intelligent Go Max'
IOG_NIGHT_START_MIN, IOG_NIGHT_END_MIN = 23*60+30, 5*60+30


def go_max_active(states):
    return states.get(IOG_TARIFF_ENTITY,{}).get('state') == IOG_GO_MAX


def _iog_night_overlap(start, end):
    day = datetime.fromtimestamp(start,TZ).date() - timedelta(days=1)
    last = datetime.fromtimestamp(end,TZ).date()
    while day <= last:
        a = datetime(day.year,day.month,day.day,23,30,tzinfo=TZ).timestamp()
        nxt = day + timedelta(days=1)
        b = datetime(nxt.year,nxt.month,nxt.day,5,30,tzinfo=TZ).timestamp()
        if start < b and a < end:
            return True
        day = nxt
    return False


def iog_dispatch_windows(states):
    """Planned and started Octopus dispatch windows across all devices."""
    windows, readable = [], False
    for eid, item in states.items():
        if not (eid.startswith('binary_sensor.octopus_energy_') and eid.endswith('_intelligent_dispatching')):
            continue
        attrs = item.get('attributes') or {}
        for key in ('planned_dispatches','started_dispatches'):
            rows = attrs.get(key)
            if not isinstance(rows, list):
                continue
            readable = True
            for row in rows:
                if isinstance(row, dict):
                    a, b = ts(row.get('start')), ts(row.get('end'))
                    if a and b and b > a:
                        windows.append((a, b))
    return windows, readable


def go_max_cheap_conflict(states, event, windows=None):
    """None when the hour is pure day rate (or tariff is Agile), else a reason."""
    if not go_max_active(states):
        return None
    s, e = ts(event.get('start')), ts(event.get('end'))
    if not s or not e or e <= s:
        return 'gomax_event_time_invalid'
    if _iog_night_overlap(s, e):
        return 'gomax_overlaps_night_window'
    if windows is None:
        windows, _ = iog_dispatch_windows(states)
    if any(s < b and a < e for a, b in windows):
        return 'gomax_overlaps_dispatch_slot'
    return None


def iog_octopus_ready_by(states, car, now):
    """On Go Max with the car Octopus-managed, HA has no planner ready-by; use
    the Octopus ready-by helper (next local occurrence). None otherwise."""
    if not go_max_active(states):
        return None
    if states.get('binary_sensor.iog_ev_planner_may_command_'+car,{}).get('state')!='off':
        return None
    raw=str(states.get('input_datetime.iog_ev_'+car+'_octopus_ready_by',{}).get('state') or '')
    try:
        hh_,mm_=(int(x) for x in raw.split(':')[:2])
    except ValueError:
        return None
    local=datetime.fromtimestamp(now,TZ)
    for add in range(0,3):
        day=local.date()+timedelta(days=add)
        when=datetime(day.year,day.month,day.day,hh_,mm_,tzinfo=TZ).timestamp()
        if when>now+1800:
            return when
    return None


IOG_DEADLINE_ENTITIES = {'ev1':'sensor.agile_ev_next_ready_by','ev2':'sensor.agile_ev_ev2_next_ready_by'}


def iog_ready_by_overlay(states, now):
    """Valuation-only copy of the deadline sensors for Octopus-managed cars on
    Go Max, whose HA planner schedule is intentionally empty. Agile: no-op."""
    used=[]
    for car,eid in IOG_DEADLINE_ENTITIES.items():
        item=states.get(eid)
        current=number((item or {}).get('attributes',{}).get('timestamp'),0) if isinstance(item,dict) else 0
        if current:
            continue
        when=iog_octopus_ready_by(states,car,now)
        if not when:
            continue
        base=copy.deepcopy(item) if isinstance(item,dict) else {'entity_id':eid,'state':'','attributes':{}}
        base.setdefault('attributes',{})
        base['attributes']=dict(base['attributes'],timestamp=float(when),next_day=datetime.fromtimestamp(when,TZ).strftime('%A'),
                                source='iog_octopus_ready_by')
        base['state']=datetime.fromtimestamp(when,TZ).strftime('%a %d %b %H:%M')
        states[eid]=base
        used.append(car+' EV deadline from Octopus ready-by '+base['state']+' (Intelligent Go Max, Octopus-managed)')
    return used


def build_problem(states, now):
    issues = []
    required = ['sensor.agile_import_rates_projected_feed','sensor.agile_export_rates_projected_feed',
                'sensor.agile_household_load_forecast_profile','sensor.agile_solar_forecast_profile',
                'sensor.agile_hot_water_slot_plan_feed']
    for eid in required:
        a=attr(states,eid)
        when=ts(a.get('generated_at'))
        if states.get(eid,{}).get('state') in BAD or not when or now-when>3600 or when>now+60:
            issues.append('Missing or stale '+eid)
    if issues: raise ValueError('; '.join(issues))
    load=attr(states,required[2]); solar=attr(states,required[3]); hw=attr(states,required[4])
    trace=hw.get('temperature_trace',[])
    if not trace: raise ValueError('Hot-water thermal trace unavailable')
    end=min(now+MAX_PLANNING_HORIZON_SECONDS,max(ts(r['end']) for r in trace),
            max(ts(r['end']) for r in load.get('next_slots',[])),max(ts(r['end']) for r in solar.get('next_slots',[])))
    rates=attr(states,required[0]); exports=attr(states,required[1])
    # Value actual offered hours inside the coupled forecast. A bank balance
    # alone does not require inventing forecasts through the next Sunday.
    official={ts(r['valid_from']):r for r in rates.get('official_results',[])}
    slots=[]
    # Current partial slot is included once, using remaining duration only.
    for r in sorted(rates.get('results',[]),key=lambda r:ts(r['valid_from'])):
        a,b=ts(r['valid_from']),ts(r['valid_to']); s,e=max(a,now),min(b,end)
        if e<=s: continue
        price=number(r.get('tariff_value_inc_vat',r.get('value_inc_vat')))
        ex=next((x for x in exports.get('results',[]) if ts(x['valid_from'])<=s<ts(x['valid_to'])),None)
        if price is None or ex is None: raise ValueError('Unpriced import/export slot')
        if ts(ex.get('valid_to'))<e-1: raise ValueError('Uncovered export-rate slot')
        thermal=next((x for x in trace if ts(x['start'])<=s<ts(x['end'])),None)
        if not thermal: raise ValueError('Uncovered thermal slot')
        if not rows_cover(trace,s,e): raise ValueError('Uncovered thermal slot')
        if not rows_cover(load.get('next_slots',[]),s,e): raise ValueError('Uncovered household-load slot')
        if not rows_cover(solar.get('next_slots',[]),s,e): raise ValueError('Uncovered solar slot')
        base=rows_at(load['next_slots'],s,e,'base_kwh')+rows_at(load['next_slots'],s,e,'aircon_overlay_kwh')
        # Exact physical heating windows; do not count nominal overlays twice.
        heat=0.
        for h in load.get('heating_next_slots',[]):
            windows=h.get('heating_energy_windows')
            heat+=rows_at(windows,s,e,'heating_kwh') if windows else rows_at([h],s,e,'predicted_total_heating_kwh')
        fraction=(e-s)/(ts(thermal['end'])-ts(thermal['start']))
        drop=(number(thermal.get('draw_drop_c'),0)+number(thermal.get('standby_drop_c'),0)+number(thermal.get('external_drop_c'),0))*fraction
        fixed=number(thermal.get('committed_energy_kwh'),0)*fraction
        ext=number(thermal.get('external_gain_c'),0)*fraction
        # Preserve active runs and disinfection; normal stored heat is replanned.
        if thermal.get('physically_heating_at_end') and s==now:
            fixed=max(fixed,number(thermal.get('energy_kwh'),0)*fraction)
            ext+=number(thermal.get('normal_gain_c'),0)*fraction
        epd=number(thermal.get('energy_per_degree_kwh'),number(hw.get('base_energy_per_degree_kwh'),.2))
        runtime=number(thermal.get('runtime_per_degree_minutes'),number(hw.get('base_runtime_per_degree_minutes'),6))
        slots.append(dict(start=s,end=e,hours=(e-s)/3600,price=price,export=number(ex.get('value_inc_vat'),0),
                          official=a in official,base=max(base,0),heat=max(heat,0),solar=max(rows_at(solar['next_slots'],s,e,'kwh'),0),
                          drop=max(drop,0),epd=max(epd,.05),hp_kw=epd*60/max(runtime,.5),fixed_hw=fixed,external_gain=ext,
                          thermal_floor=number(thermal.get('pre_heat_floor_c'),number(hw.get('protection_floor_c'),42)),
                          live_hw_kwh=rows_at(hw.get('selected_slots',[]),s,e,'available_kwh')+rows_at(hw.get('disinfection_slots',[]),s,e,'available_kwh'),
                          live_tank_end_c=number(thermal.get('end_temperature_c'),number(hw.get('terminal_tank_temperature_c'),50))))
    if not slots or slots[-1]['end']-now<6*3600: raise ValueError('Insufficient live forecast coverage')
    if any(abs(a['end']-b['start'])>1 for a,b in zip(slots,slots[1:])): raise ValueError('Gap in forecast coverage')
    capacity=value(states,'sensor.agile_battery_capacity')
    soc=value(states,'sensor.givtcp_your_inverter_serial_soc')
    power=value(states,'sensor.agile_battery_max_charge_power')
    discharge=value(states,'sensor.agile_battery_max_discharge_power')
    if any(x is None for x in [capacity,soc,power,discharge]) or capacity<=0: raise ValueError('Battery telemetry unavailable')
    if not battery_telemetry_fresh(states, now): raise ValueError('Battery telemetry stale')
    floor=value(states,'sensor.agile_battery_operating_floor_percent',4)*capacity/100
    battery=dict(capacity=capacity,initial=capacity*soc/100,floor=floor,charge_kw=power/1000,
                 discharge_kw=discharge/1000,eta_c=.953,eta_d=.871)
    temp=value(states,'sensor.agile_hot_water_tank_temperature_current')
    if temp is None or not on(states,'binary_sensor.agile_hot_water_temperature_fresh'): raise ValueError('Tank telemetry unavailable or stale')
    tank=dict(initial=temp,maximum=number(hw.get('normal_target_upper_bound_c'),50),floor=number(hw.get('protection_floor_c'),42),
              terminal=number(hw.get('terminal_minimum_temperature_c'),temp),minimum_minutes=max(20,number(hw.get('minimum_useful_runtime_minutes'),20)))
    ev=[]
    ev_horizon_gaps=[]
    context=attr(states,'binary_sensor.agile_ev_home_charge_context')
    for car,deadline_entity in [('ev1','sensor.agile_ev_next_ready_by'),('ev2','sensor.agile_ev_ev2_next_ready_by')]:
        demand=value(states,f'sensor.agile_ev_{car}_energy_needed',0)
        deadline=number(attr(states,deadline_entity).get('timestamp'),0)
        if demand>0:
            if not context.get(car+'_home_charge_context'): issues.append(car+' unavailable; EV demand excluded'); continue
            if not deadline:
                raise ValueError(car+' charge deadline unavailable')
            if deadline<=now: raise ValueError(car+' departure already passed')
            ev.append(dict(name=car,energy=demand,deadline=deadline))
    jobs=[]
    for name in ['dishwasher','washing_machine','tumble_dryer']:
        if not on(states,f'input_boolean.agile_happy_hours_{name}_ready'): continue
        energy=value(states,f'input_number.agile_happy_hours_{name}_kwh',1)
        minutes=value(states,f'input_number.agile_happy_hours_{name}_minutes',120)
        deadline=ts(states.get(f'input_datetime.agile_happy_hours_{name}_deadline',{}).get('state'))
        earliest=ts(states.get(f'input_datetime.agile_happy_hours_{name}_earliest',{}).get('state')) or now
        if deadline<=now or deadline>slots[-1]['end']: raise ValueError(name+' needs a future deadline within the covered horizon')
        power_eid={'dishwasher':'sensor.dishwasher_plug_power','tumble_dryer':'sensor.tumble_dryer_plug_power'}.get(name)
        if power_eid and value(states,power_eid,0)>10: raise ValueError(name+' is already running; clear Ready')
        jobs.append(dict(name=name,energy=energy,duration=minutes*60,deadline=deadline,earliest=max(now,earliest)))
    # Remove an explicit queued appliance expectation from historical base, once.
    # It is returned as a movable job in every counterfactual, including baseline.
    appliance_removed=0.
    for job in jobs:
        eligible=[i for i,s in enumerate(slots) if s['start']>=job['earliest'] and s['end']<=job['deadline']]
        total=sum(slots[i]['base'] for i in eligible)
        remove=min(job['energy'],total)
        for i in eligible:
            slots[i]['base']-=remove*slots[i]['base']/total if total else 0
        appliance_removed+=remove
    limit=value(states,'input_number.agile_happy_hours_site_import_limit_kw',13.8)
    ev_kw=value(states,'input_number.agile_ev_charger_power_kw',7.3)
    return dict(slots=slots,battery=battery,tank=tank,ev=ev,jobs=jobs,site_kw=limit,ev_kw=ev_kw,issues=issues,
                states=states,ev_horizon_gaps=ev_horizon_gaps,hh_horizon_required_until=0,
                hh_horizon_gap=None,
                appliance_removed=appliance_removed,now=now)


def meter_cost(s, imp, exp, free):
    # Do not pretend a negative-price booked hour earns an extra reward.
    # Preserve negative prices: avoid spending another token on that window.
    return max(imp,0)*(min(s['price'],0) if free else s['price'])-max(exp,0)*s['export']


def thermal_schedule(p, load, free):
    """Quarter-degree DP, full-slot contiguous calls, exact temperature transitions.

    Point forecast draw/standby is held fixed across counterfactuals. This is an
    estimate, not a command or replacement for the deployed thermal controller.
    """
    tank=p['tank']; slots=p['slots']; current={int(tank['initial']*4):(0.,tank['initial'],[])}
    for i,s in enumerate(slots):
        out={}; cap=min(s['hp_kw']*s['hours'],max(0,p['site_kw']*s['hours']-max(load[i]-s['solar'],0)))
        # One shared heat pump: preserve comfort heating; do not invent
        # simultaneous DHW and space heat or an unvalidated recovery shift.
        if s['heat'] > .01: cap=0.
        for _,(cost,temp,path) in current.items():
            # Scale estimated standby with the candidate tank-to-room delta.
            drop=s['drop']*max(.8,min(1.2,(temp-20)/max(tank['initial']-20,1)))
            natural=temp-drop+s['external_gain']
            room=max(0,(tank['maximum']-natural)*s['epd'])
            minimum=s['hp_kw']*tank['minimum_minutes']/60
            actions=[0.]
            if s['hours']*60>=tank['minimum_minutes']:
                # Avoid tiny calls; retain a common floor and terminal inventory.
                actions += [min(cap,room)]
                actions += [x*s['epd']/2 for x in range(1,math.ceil(room/s['epd']*2)+1) if minimum<=x*s['epd']/2<=min(cap,room)]
            for energy in set(round(x,6) for x in actions if x==0 or x>=minimum-1e-6):
                after=natural+energy/s['epd']
                if after+1e-6<max(tank['floor'],s['thermal_floor']) or after>max(tank['maximum'],temp,natural)+1e-6: continue
                # A heating call cannot erase a forecast floor breach before it.
                if energy>0 and natural<tank['floor']-.25: continue
                net=load[i]+s['fixed_hw']+energy-s['solar']
                c=cost+meter_cost(s,max(net,0),max(-net,0),free[i])
                key=int(after*4)
                old=out.get(key)
                if old is None or c<old[0]-1e-8: out[key]=(c,after,path+[energy+s['fixed_hw']])
        if not out: raise ValueError('Thermal counterfactual infeasible; retain existing plan')
        current=out
    eligible=[v for v in current.values() if v[1]+1e-6>=tank['terminal']]
    if not eligible: raise ValueError('Thermal terminal inventory cannot be matched')
    best=min(eligible,key=lambda x:x[0]); return best[2],best[1]


def allocate(p, free):
    slots=p['slots']; loads=[s['base']+s['heat'] for s in slots]; components={}
    # Whole appliance cycles: all half-hours, including spill beyond Happy Hour.
    for job in sorted(p['jobs'],key=lambda j:j['deadline']):
        options=[]
        for s in slots:
            start=s['start']; end=start+job['duration']
            if start<job['earliest'] or end>job['deadline']: continue
            profile=[max(0,min(end,x['end'])-max(start,x['start']))/job['duration']*job['energy'] for x in slots]
            if abs(sum(profile)-job['energy'])>1e-5: continue
            if any(loads[i]+e>p['site_kw']*x['hours']+1e-6 for i,(x,e) in enumerate(zip(slots,profile))): continue
            cost=sum(meter_cost(x,max(loads[i]+e-x['solar'],0),max(x['solar']-loads[i]-e,0),free[i])-meter_cost(x,max(loads[i]-x['solar'],0),max(x['solar']-loads[i],0),free[i]) for i,(x,e) in enumerate(zip(slots,profile)))
            options.append((cost,start,profile))
        if not options: raise ValueError(job['name']+' has no complete feasible cycle')
        _,_,prof=min(options); components[job['name']]=prof
        loads=[a+b for a,b in zip(loads,prof)]
    if p.get('retain_live_hot_water'):
        hw=[slot['live_hw_kwh'] for slot in slots];terminal_temp=slots[-1]['live_tank_end_c']
    else:
        hw,terminal_temp=thermal_schedule(p,loads,free)
    loads=[a+b for a,b in zip(loads,hw)];components['hot_water']=hw
    ev_plan=allocate_ev_with_tail(p,free,loads)
    components['ev_site']=ev_plan['prefix_site_kwh']
    components.update(ev_plan['prefix_car_upper_kwh'])
    loads=[a+b for a,b in zip(loads,components['ev_site'])]
    return loads,components,terminal_temp,ev_plan


def battery_schedule(p, loads, free):
    b=p['battery']; step=.25; initial=b['initial'];current={int(initial/step):(0.,initial,[])}
    for i,s in enumerate(p['slots']):
        out={}; net=loads[i]-s['solar']; dt=s['hours']
        for _,(cost,energy,path) in current.items():
            charge=min(b['charge_kw']*dt,(b['capacity']-energy)/b['eta_c'],max(0,p['site_kw']*dt-max(net,0)))
            discharge=min(b['discharge_kw']*dt,max(0,energy-b['floor'])*b['eta_d'])
            actions={0.,charge,-discharge}
            actions.update(k*step for k in range(1,int(charge/step)+1))
            actions.update(-k*step for k in range(1,int(discharge/step)+1))
            if net>0: actions.add(-min(net,discharge))
            else: actions.add(min(-net,charge))
            terminal=max(b['floor'],initial)
            if i==len(p['slots'])-1:
                delta=(terminal-energy)/b['eta_c'] if terminal>=energy else (terminal-energy)*b['eta_d']
                if -discharge-1e-6<=delta<=charge+1e-6: actions.add(delta)
            for delta in actions:
                after=energy+delta*b['eta_c'] if delta>=0 else energy+delta/b['eta_d']
                if after<min(b['floor'],initial)-1e-6 or after>b['capacity']+1e-6: continue
                meter=net+delta;imp=max(meter,0);exp=max(-meter,0)
                if imp>p['site_kw']*dt+1e-6: continue
                # Conservative half-hour allowance guarantees <=16kWh/hour.
                if free[i] and imp>16*dt+1e-6: continue
                c=cost+meter_cost(s,imp,exp,free[i]);key=int(after/step)
                if i==len(p['slots'])-1 and abs(after-terminal)<1e-5:key=-1
                old=out.get(key)
                if old is None or c<old[0]-1e-8: out[key]=(c,after,path+[dict(import_kwh=imp,export_kwh=exp,battery_ac_kwh=delta,stored_kwh=after)])
        if not out: raise ValueError('Shared import/battery constraints infeasible')
        current=out
    terminal=max(b['floor'],initial)
    choices=[v for v in current.values() if abs(v[1]-terminal)<1e-5]
    if not choices: raise ValueError('Battery terminal inventory cannot be matched')
    # Equal minimum terminal requirement in every counterfactual; reject profit
    # obtained merely by ending with less stored energy than the reference.
    best=min(choices,key=lambda x:x[0]);return best


def evaluate(p, events):
    free=[any(ts(e['start'])<=s['start'] and s['end']<=ts(e['end']) for e in events) for s in p['slots']]
    loads,components,temp,ev_plan=allocate(p,free)
    cost,stored,trace=battery_schedule(p,loads,free)
    cost+=ev_plan['tail_cost_p']
    summary={k:round(sum(v for v,f in zip(prof,free) if f),3) for k,prof in components.items()}
    summary['battery_charge']=round(sum(max(r['battery_ac_kwh'],0) for r,f in zip(trace,free) if f),3)
    suggestions=[]
    for job in p['jobs']:
        profile=components[job['name']]
        chosen=[s for s,kwh in zip(p['slots'],profile) if kwh>1e-6]
        if chosen:suggestions.append(dict(name=job['name'],start=stamp(chosen[0]['start']),end=stamp(chosen[0]['start']+job['duration']),energy_kwh=job['energy']))
    summary['household_and_heating']=round(sum(s['base']+s['heat'] for s,f in zip(p['slots'],free) if f),3)
    return dict(cost_p=cost,terminal_battery_kwh=stored,terminal_tank_c=temp,components=summary,
                free_import_kwh=round(sum(r['import_kwh'] for r,f in zip(trace,free) if f),3),trace=trace,profiles=components,loads=loads,suggested_jobs=suggestions,
                ev_tail_cost_p=ev_plan['tail_cost_p'],ev_tariff_horizon_end=ev_plan['tail_end_ts'])


def reschedule_options(p, confirmed, offered, balance, token_value_gbp, minimum_saving_gbp):
    """Compare keeping each live booking with one-for-one replacements.

    Replacement plans are advisory until the executor rechecks live joined
    events, balance, event availability, and complete joint-horizon coverage.
    We conservatively price the full replacement because cancellation refund
    timing is not a documented guarantee in the live schema.
    """
    if balance < 1:
        return []
    options=[]
    for old in confirmed:
        if not old.get('code') or ts(old.get('start')) <= p['now']+RESCHEDULE_MIN_LEAD_SECONDS or ts(old.get('end')) <= p['now']:
            continue
        # Winter bookings have no provider restoration price, and cancellation
        # refunds are unverified, so they are never offered for replacement.
        try:
            token_cost(old)
        except TokenPriceUnknown:
            continue
        remaining=[e for e in confirmed if str(e.get('id'))!=str(old.get('id'))]
        for new in offered:
            if str(new.get('id'))==str(old.get('id')) or ts(new.get('start')) <= p['now']+RESCHEDULE_MIN_LEAD_SECONDS:
                continue
            if not legal_event(new,remaining,p['now'])['ok'] or not budget_affordable([new],balance):
                continue
            selected=[s for s in p['slots'] if ts(new['start'])<=s['start'] and s['end']<=ts(new['end'])]
            if abs(sum(s['hours'] for s in selected)-1.)>1e-6:
                continue
            try:
                keep=evaluate(p,confirmed)
                trial=evaluate(p,[*remaining,new])
            except ValueError as exc:
                options.append(dict(old_event=dict(old),replacement_event=dict(new),status='infeasible',reason=str(exc)))
                continue
            saving=(keep['cost_p']-trial['cost_p'])/100
            cost_tokens=token_cost(new)
            score=saving-cost_tokens*token_value_gbp
            options.append(dict(old_event=dict(old,label=label(old)),
                replacement_event=dict(new,label=label(new)),token_cost=cost_tokens,
                status='evaluated',official=all(s['official'] for s in selected),
                saving_gbp=round(saving,3),score_gbp=round(score,3),
                conservative_extra_token_value_gbp=round(cost_tokens*token_value_gbp,3),
                shifted_loads=trial['components'],free_import_kwh=trial['free_import_kwh'],
                suggested_jobs=trial['suggested_jobs'],terminal_battery_kwh=round(trial['terminal_battery_kwh'],3),
                terminal_tank_c=round(trial['terminal_tank_c'],2)))
    return sorted(options,key=lambda x:x.get('score_gbp',-math.inf),reverse=True)


def joint_coverage_complete(problem):
    """True only when EV deadlines and the Happy Hours comparison window are covered."""
    return not problem.get('ev_horizon_gaps') and not problem.get('hh_horizon_gap')


def octopus_catalogue():
    """Read current typed Happy Hours; never log or persist API credentials."""
    entries=json.loads(Path('/config/.storage/core.config_entries').read_text())['data']['entries']
    config=next(e['data'] for e in entries if e.get('domain')=='octopus_energy' and e.get('data',{}).get('account_id','').lower().replace('-','_')==ACCOUNT)
    api=octopus_api(config)
    data=api['catalogue']
    joined=data['account']['joinedEvents']; region=(data['account'].get('signedUpMeterPoint') or {}).get('regionId')
    events=data['events']
    by_id={str(e['id']):e for e in events}
    booked=[dict(id=e['eventId'],start=e['startAt'],end=e['endAt'],event_type=e['eventType'],
                 code=(by_id.get(str(e['eventId'])) or {}).get('code'))
            for e in joined if e['eventType']=='WEEKEND_HAPPY_HOUR']
    ids={str(e['id']) for e in booked}
    available=[dict(id=e['id'],code=e['code'],start=e['startAt'],end=e['endAt'],availability=e['capacityStatus'],event_type=e['eventType']) for e in events if e['eventType']=='WEEKEND_HAPPY_HOUR' and str(e['id']) not in ids and (not e.get('targetRegion') or any(str(r['regionId'])==str(region) for r in e['targetRegion']))]
    return dict(booked=booked,available=available,balance=int(data['account']['tokenBalance']),
                event_codes_complete=all(e.get('code') for e in booked),api=api)


def octopus_api(config):
    """Create an authenticated Octopus API session; never log its credentials."""
    def graphql(url,query,token=None):
        headers={'Content-Type':'application/json'}
        if token: headers['Authorization']=token
        with urlopen(Request(url,data=json.dumps({'query':query}).encode(),headers=headers),timeout=20) as response:
            body=json.load(response)
        if body.get('errors') or not body.get('data'):
            raise ValueError('Octopus GraphQL request failed')
        return body['data']
    key=json.dumps(config['api_key'])
    auth=graphql('https://api.octopus.energy/v1/graphql/', 'mutation { obtainKrakenToken(input: {APIKey: '+key+'}) {token} }')
    token=auth['obtainKrakenToken']['token']
    account=json.dumps(config['account_id'])
    api=dict(config=config,graphql=graphql,token=token)
    api['catalogue']=refresh_octopus_catalogue(api)
    return api


def refresh_octopus_catalogue(api):
    account=json.dumps(api['config']['account_id'])
    query='query { savingSessions { events(includeDev:false) {id code startAt endAt eventType capacityStatus targetRegion {regionId}} account(accountNumber:'+account+') {tokenBalance signedUpMeterPoint {regionId} joinedEvents {eventId startAt endAt eventType}} }}'
    return api['graphql']('https://api.backend.octopus.energy/v1/graphql/',query,api['token'])['savingSessions']


def octopus_mutation_query(mutation, input_fields):
    """Build a mutation using the operation's schema-verified result fields."""
    fields=', '.join(f'{key}: {json.dumps(value)}' for key,value in input_fields.items())
    selections={
        'cancelSavingSessionsWeekendHappyHourBooking':'accountNumber',
        'bookSavingSessionsWeekendHappyHourEvent':'bookedEvent { eventId startAt endAt eventType }',
    }
    selection=selections.get(mutation)
    if not selection:
        raise ValueError('Unsupported Happy Hour mutation')
    return f'mutation {{ {mutation}(input: {{{fields}}}) {{ {selection} }} }}'


def octopus_mutation(api, mutation, input_fields, expected_event_id=None):
    """Run one explicit mutation; never expose request or response bodies."""
    query=octopus_mutation_query(mutation,input_fields)
    try:
        data=api['graphql']('https://api.backend.octopus.energy/v1/graphql/',query,api['token'])
        value=data.get(mutation)
        if mutation=='cancelSavingSessionsWeekendHappyHourBooking':
            return bool(isinstance(value,dict) and str(value.get('accountNumber',''))==str(api['config']['account_id']))
        booked=value.get('bookedEvent') if isinstance(value,dict) else None
        if not isinstance(booked,dict) or expected_event_id is None:
            return False
        return str(booked.get('eventId',''))==str(expected_event_id)
    except Exception:
        # A transport or GraphQL failure can be ambiguous; callers must reread
        # joined events and must never infer that the mutation did not happen.
        return None


def live_access():
    from home_assistant_access import get_access_token, BASE_URL
    return get_access_token(),BASE_URL


def ha_service(token, base_url, domain, service, data):
    body=json.dumps(data).encode()
    req=Request(base_url+f'/api/services/{domain}/{service}',data=body,
                headers={'Authorization':' '.join(['Bearer',token]),'Content-Type':'application/json'})
    with urlopen(req,timeout=20) as response:
        return response.status in (200,201)


def write_reschedule_state(token, base_url, attempt, status):
    # Mark the transaction unresolved first. If the second HA write fails or
    # the process stops between calls, the next invocation still fails closed.
    ha_service(token,base_url,'input_text','set_value',dict(entity_id='input_text.agile_happy_hours_reschedule_status',value=status[:240]))
    ha_service(token,base_url,'input_text','set_value',dict(entity_id='input_text.agile_happy_hours_reschedule_attempt',value=attempt))


def pause_reschedule(token, base_url, attempt, status, message):
    write_reschedule_state(token,base_url,attempt,status)
    ha_service(token,base_url,'input_boolean','turn_off',dict(entity_id='input_boolean.agile_happy_hours_auto_booking'))
    ha_service(token,base_url,'persistent_notification','create',dict(
        notification_id='agile_happy_hours_reschedule',title='Happy Hour reschedule needs attention',message=message))


def catalogue_views(catalogue):
    joined=catalogue['account']['joinedEvents']
    events=catalogue['events']
    by_id={str(e['id']):e for e in events}
    booked=[dict(id=e['eventId'],code=(by_id.get(str(e['eventId'])) or {}).get('code'),
                 start=e['startAt'],end=e['endAt'],event_type=e['eventType'])
            for e in joined if e.get('eventType')=='WEEKEND_HAPPY_HOUR']
    available=[dict(id=e['id'],code=e.get('code'),start=e['startAt'],end=e['endAt'],
                    availability=e.get('capacityStatus'),event_type=e['eventType'])
               for e in events if e.get('eventType')=='WEEKEND_HAPPY_HOUR'
               and str(e['id']) not in {str(x['id']) for x in booked}]
    return booked,available,int(catalogue['account']['tokenBalance'])


def event_fits_joined(booked, candidate):
    return legal_event(candidate,booked,time.time()).get('ok') is True


def reschedule_attempt_block_reason(prior, status, pair):
    """Fail closed on repeated pairs and any unfinished prior transaction."""
    if status in {'starting','cancelled','uncertain_cancel','uncertain_booking','uncertain_operation','recovery_needed'}:
        return 'A previous Happy Hour transaction is unresolved; inspect joined events and balance before another action.'
    # Only this explicit terminal state is written before any provider
    # mutation; it permits a fresh recommendation after a changed binding.
    if status!='stopped_binding' and prior and (prior==pair or prior.startswith(pair+':')):
        return 'This Happy Hour action was already attempted; inspect joined events before clearing its marker.'
    return None


def _executor_controls_ready(states):
    return (states.get('input_boolean.agile_happy_hours_auto_booking',{}).get('state')=='on'
            and states.get('input_boolean.agile_energy_live_mode',{}).get('state')=='on'
            and states.get('input_boolean.agile_control_paused',{}).get('state')=='off'
            and states.get('input_boolean.agile_startup_plan_hold',{}).get('state')=='off')


def _executor_decision(states, now):
    """Read the ordinary already-published selector; do not recompute it."""
    entity=states.get('sensor.agile_happy_hours_selector',{})
    attrs=entity.get('attributes') or {}
    if entity.get('state') not in ('recommend','reschedule') or attrs.get('mode')!='automatic' or attrs.get('booking_ready') is not True:
        raise ValueError('selector_not_ready')
    for name in ('generated_at','catalogue_fetched_at'):
        when=ts(attrs.get(name))
        if not when or not 0<=now-when<180:
            raise ValueError('selector_or_catalogue_stale')
    diag=attrs.get('coverage_diagnostics')
    binding=diag.get('booking_binding') if isinstance(diag,dict) else None
    if not isinstance(binding,dict):
        raise ValueError('booking_binding_missing')
    if not _executor_controls_ready(states):
        raise ValueError('control_guard_not_ready')
    revalidate_booking_snapshot(states,now,binding)
    events=attrs.get('recommended_events')
    if not isinstance(events,list) or not events or not isinstance(events[0],dict):
        raise ValueError('recommended_event_missing')
    conflict=go_max_cheap_conflict(states,events[0])
    if conflict:
        raise ValueError(conflict)
    decision={'kind':entity['state'],'binding':dict(binding),'generated_at':attrs['generated_at'],
              'catalogue_fetched_at':attrs['catalogue_fetched_at'],'new':dict(events[0])}
    if entity['state']=='reschedule':
        plan=attrs.get('reschedule_plan')
        if not isinstance(plan,dict) or not isinstance(plan.get('old_event'),dict) or not isinstance(plan.get('replacement_event'),dict):
            raise ValueError('replacement_plan_missing')
        decision['old']=dict(plan['old_event'])
        if not _same_happy_hour(decision['new'],plan['replacement_event']):
            raise ValueError('replacement_recommendation_mismatch')
    return decision


def _same_happy_hour(a,b):
    if not isinstance(a,dict) or not isinstance(b,dict):
        return False
    return (a.get('id') not in (None,'') and str(a.get('id'))==str(b.get('id'))
            and bool(a.get('code')) and a.get('code')==b.get('code')
            and a.get('event_type')=='WEEKEND_HAPPY_HOUR'
            and b.get('event_type')=='WEEKEND_HAPPY_HOUR'
            and ts(a.get('start'))>0 and ts(a.get('start'))==ts(b.get('start'))
            and ts(a.get('end'))>ts(a.get('start')) and ts(a.get('end'))==ts(b.get('end')))


def _decision_revalidate(token,base_url,expected):
    states=live_states(token,base_url)
    current=_executor_decision(states,time.time())
    if (current['kind']!=expected['kind'] or current['binding']!=expected['binding']
            or current['generated_at']!=expected['generated_at']
            or current['catalogue_fetched_at']!=expected['catalogue_fetched_at']
            or not _same_happy_hour(current['new'],expected['new'])
            or (current['kind']=='reschedule' and not _same_happy_hour(current['old'],expected['old']))):
        raise ValueError('booking_recommendation_changed')
    return states


def _provider_offer(data,expected,joined,balance,now):
    matches=[e for e in data if _same_happy_hour(e,expected)]
    if len(matches)!=1:
        raise ValueError('provider_offer_identity_changed')
    offer=matches[0]
    # A selector label cannot substitute for the live provider state. Winter
    # offers carry no provider quote, so they are re-priced here from the
    # fresh raw balance (worst-case bound) or this weekend's observed debit.
    if offer.get('token_cost_source')!=AUTHENTICATED_QUOTE_SOURCE:
        offer=price_offer(offer,balance,load_price_store())
    source,expected_source=offer.get('token_cost_source'),expected.get('token_cost_source')
    if AUTHENTICATED_QUOTE_SOURCE in (source,expected_source):
        if source!=expected_source or token_cost(offer)!=token_cost(expected):
            raise ValueError('provider_token_price_changed')
    elif source not in (OBSERVED_DEBIT_SOURCE,WORST_CASE_SOURCE):
        raise ValueError('fresh_provider_token_quote_missing')
    elif token_cost(offer)>token_cost(expected):
        # The live bound may only fall (spent elsewhere); a higher bound
        # was not covered by the selector's score.
        raise ValueError('provider_token_price_changed')
    if not budget_affordable([offer],balance):
        raise ValueError('insufficient_raw_tokens')
    if legal_event(offer,joined,now).get('ok') is not True:
        raise ValueError('provider_offer_not_legal_or_available')
    return offer


def _provider_joined(data,expected):
    # joinedEvents does not provide a code; verify its authenticated identity,
    # type and exact times without requiring the offer still be listed.
    matches=[e for e in data if str(e.get('id'))==str(expected.get('id'))
             and e.get('event_type')=='WEEKEND_HAPPY_HOUR'
             and ts(e.get('start'))==ts(expected.get('start'))>0
             and ts(e.get('end'))==ts(expected.get('end'))>ts(e.get('start'))]
    if len(matches)!=1:
        raise ValueError('joined_event_identity_changed')
    return matches[0]


def _persist_attempt(token,base_url,attempt,status):
    write_reschedule_state(token,base_url,attempt,status)
    states=live_states(token,base_url)
    if (states.get('input_text.agile_happy_hours_reschedule_status',{}).get('state')!=status
            or states.get('input_text.agile_happy_hours_reschedule_attempt',{}).get('state')!=attempt):
        raise ValueError('attempt_marker_not_persisted')


def _persist_book_marker(token,base_url,states,event):
    entity=states.get('input_text.agile_happy_hours_last_attempt',{})
    original=entity.get('state','')
    prior=original
    if prior in BAD:
        prior=''
    event_id=str(event.get('id',''))
    if not event_id or ',' in event_id or event_id in {x.strip() for x in prior.split(',') if x.strip()}:
        raise ValueError('booking_already_attempted')
    marker=','.join(x for x in (prior,event_id) if x)
    maximum=number((entity.get('attributes') or {}).get('max'))
    if maximum is None or len(marker)>int(maximum):
        raise ValueError('booking_attempt_journal_full')
    if not ha_service(token,base_url,'input_text','set_value',dict(entity_id='input_text.agile_happy_hours_last_attempt',value=marker)):
        raise ValueError('booking_attempt_marker_write_failed')
    written=live_states(token,base_url).get('input_text.agile_happy_hours_last_attempt',{}).get('state')
    if written!=marker:
        raise ValueError('booking_attempt_marker_not_persisted')
    return original,marker


def _release_unissued_book_marker(token,base_url,original,marker):
    """Undo only our exact append when no provider mutation was attempted."""
    entity='input_text.agile_happy_hours_last_attempt'
    current=live_states(token,base_url).get(entity,{}).get('state')
    if current!=marker:
        raise ValueError('booking_attempt_marker_changed')
    if not ha_service(token,base_url,'input_text','set_value',dict(entity_id=entity,value=original)):
        raise ValueError('booking_attempt_marker_release_failed')
    if live_states(token,base_url).get(entity,{}).get('state')!=original:
        raise ValueError('booking_attempt_marker_release_not_verified')


def _pause_transaction(token,base_url,attempt,status,message):
    pause_reschedule(token,base_url,attempt,status,message)
    return dict(state=status,reason=message)


def run_reschedule():
    """Execute one published booking or replacement, with no blind retries."""
    lock_path=Path('/config/agile_energy_learning/happy-hours-execute.lock')
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(state='stopped',reason='Another Happy Hours action is in progress.')
        token,base_url=live_access()
        states=live_states(token,base_url)
        decision=_executor_decision(states,time.time())
        prior=states.get('input_text.agile_happy_hours_reschedule_attempt',{}).get('state','')
        status=states.get('input_text.agile_happy_hours_reschedule_status',{}).get('state','')
        if prior in BAD: prior=''
        if status in BAD: status=''
        new=decision['new']
        pair=('book:'+str(new.get('id')) if decision['kind']=='recommend'
              else 'replace:'+str(decision['old'].get('id'))+':'+str(new.get('id')))
        blocked=reschedule_attempt_block_reason(prior,status,pair)
        if blocked:
            return dict(state='stopped',reason=blocked)

        # A selector's self-reported price is not provider evidence. Unknown
        # winter token prices stop here, before provider or HA mutations.
        token_cost(new)
        if decision['kind']=='reschedule':
            token_cost(decision['old'])
        api=octopus_api_from_storage()
        snapshot=dict_from_catalogue(api['catalogue'])
        booked,available,balance=snapshot['booked'],snapshot['available'],snapshot['balance']
        new_live=_provider_offer(available,new,booked,balance,time.time()) if decision['kind']=='recommend' else None
        old_live=None
        if decision['kind']=='reschedule':
            old_live=_provider_joined(booked,decision['old'])
            if not _same_happy_hour(old_live,decision['old']):
                return dict(state='stopped',reason='The old event code or identity is unavailable for cancellation.')
            # Price both old and replacement before cancellation, including
            # the possibility that the provider does not refund immediately.
            if old_live.get('token_cost_source')!='octopus_authenticated_quote':
                return dict(state='stopped',reason='A fresh authenticated restoration price is unavailable; the old booking is preserved.')
            token_cost(old_live)
            others=[e for e in booked if str(e.get('id'))!=str(old_live['id'])]
            new_live=_provider_offer(available,new,others,balance,time.time())
            if not budget_affordable([old_live],balance):
                return dict(state='stopped',reason='Insufficient current tokens for a safe restoration if needed.')
            if ts(old_live['start'])<=time.time()+RESCHEDULE_MIN_LEAD_SECONDS:
                return dict(state='stopped',reason='Old event is too close to cancellation.')

        attempt=pair+':'+str(int(time.time()))
        _persist_attempt(token,base_url,attempt,'starting')
        try:
            _decision_revalidate(token,base_url,decision)
            preflight=dict_from_catalogue(refresh_octopus_catalogue(api))
            if decision['kind']=='recommend':
                new_live=_provider_offer(preflight['available'],new_live,preflight['booked'],preflight['balance'],time.time())
            else:
                current_old=_provider_joined(preflight['booked'],old_live)
                if not _same_happy_hour(current_old,old_live) or not budget_affordable([old_live],preflight['balance']):
                    raise ValueError('old_booking_or_recovery_budget_changed')
                others=[e for e in preflight['booked'] if str(e.get('id'))!=str(old_live['id'])]
                new_live=_provider_offer(preflight['available'],new_live,others,preflight['balance'],time.time())
                if ts(old_live['start'])<=time.time()+RESCHEDULE_MIN_LEAD_SECONDS:
                    raise ValueError('cancellation_cutoff_reached')
            _decision_revalidate(token,base_url,decision)
        except Exception:
            _persist_attempt(token,base_url,attempt,'stopped_binding')
            return dict(state='stopped',reason='Generation, provider offer or token budget changed before the action.')

        if decision['kind']=='recommend':
            # Persist only after provider preflight, but still before any
            # mutation. A changed generation before the call can safely undo
            # this exact append; a crash leaves 'starting' unresolved.
            original,marker=_persist_book_marker(token,base_url,live_states(token,base_url),new_live)
            try:
                _decision_revalidate(token,base_url,decision)
            except Exception:
                _release_unissued_book_marker(token,base_url,original,marker)
                _persist_attempt(token,base_url,attempt,'stopped_binding')
                return dict(state='stopped',reason='Generation or recommendation changed before the provider action.')
            octopus_mutation(api,'bookSavingSessionsWeekendHappyHourEvent',
                dict(accountNumber=api['config']['account_id'],eventCode=new_live['code']),
                expected_event_id=new_live['id'])
            try:
                final=dict_from_catalogue(refresh_octopus_catalogue(api))
                _provider_joined(final['booked'],new_live)
            except Exception:
                return _pause_transaction(token,base_url,attempt,'uncertain_booking',
                    'Booking outcome is not confirmed by Octopus. Automatic booking is stopped; check joined events before retrying.')
            _persist_attempt(token,base_url,attempt,'completed')
            learned=record_booking_debit(token,base_url,new,new_live,preflight['balance'],final['balance'])
            ha_service(token,base_url,'homeassistant','update_entity',dict(entity_id='sensor.agile_happy_hours_selector'))
            return dict(state='completed',reason='One Happy Hour booking is confirmed by Octopus.',
                        balance_before=preflight['balance'],balance_after=final['balance'],learned=learned)

        cancel_result=octopus_mutation(api,'cancelSavingSessionsWeekendHappyHourBooking',
            dict(accountNumber=api['config']['account_id'],eventCode=old_live['code']))
        try:
            after=dict_from_catalogue(refresh_octopus_catalogue(api))
        except Exception:
            return _pause_transaction(token,base_url,attempt,'uncertain_cancel',
                'Cancellation outcome is not confirmed by Octopus. Automatic booking is stopped; inspect the provider before retrying.')
        if any(str(e.get('id'))==str(old_live['id']) for e in after['booked']):
            return _pause_transaction(token,base_url,attempt,'uncertain_cancel',
                'The old event still appears joined after a cancellation attempt. Automatic booking is stopped; check Octopus before retrying.')
        _persist_attempt(token,base_url,attempt,'cancelled')
        try:
            _decision_revalidate(token,base_url,decision)
            replacement=_provider_offer(after['available'],new_live,after['booked'],after['balance'],time.time())
        except Exception:
            restored=restore_old_booking(api,old_live,after['booked'],after['available'],after['balance'],
                authorize=lambda: _decision_revalidate(token,base_url,decision))
            return _pause_transaction(token,base_url,attempt,'restored_old' if restored else 'recovery_needed',
                'Replacement preconditions changed after cancellation. '+('The old booking was restored and confirmed.' if restored else 'Automatic restoration was not confirmed; check Octopus now.'))
        # Write the destination id before the second provider mutation too.
        try:
            _persist_book_marker(token,base_url,live_states(token,base_url),replacement)
        except Exception:
            try:
                recovery=dict_from_catalogue(refresh_octopus_catalogue(api))
            except Exception:
                recovery={'booked':[],'available':[],'balance':0}
            restored=restore_old_booking(api,old_live,recovery['booked'],recovery['available'],recovery['balance'],
                authorize=lambda: _decision_revalidate(token,base_url,decision))
            return _pause_transaction(token,base_url,attempt,'restored_old' if restored else 'recovery_needed',
                'The replacement attempt marker could not be persisted. '+('The old booking was restored and confirmed.' if restored else 'Automatic restoration was not confirmed; check Octopus now.'))
        try:
            _decision_revalidate(token,base_url,decision)
            latest=dict_from_catalogue(refresh_octopus_catalogue(api))
            if any(str(e.get('id'))==str(old_live['id']) for e in latest['booked']):
                raise ValueError('old_event_rejoined')
            replacement=_provider_offer(latest['available'],replacement,latest['booked'],latest['balance'],time.time())
            _decision_revalidate(token,base_url,decision)
        except Exception:
            try:
                recovery=dict_from_catalogue(refresh_octopus_catalogue(api))
            except Exception:
                recovery={'booked':[],'available':[],'balance':0}
            restored=restore_old_booking(api,old_live,recovery['booked'],recovery['available'],recovery['balance'],
                authorize=lambda: _decision_revalidate(token,base_url,decision))
            return _pause_transaction(token,base_url,attempt,'restored_old' if restored else 'recovery_needed',
                'The generation changed before replacement booking. '+('The old booking was restored and confirmed.' if restored else 'Automatic restoration was not confirmed; check Octopus now.'))
        octopus_mutation(api,'bookSavingSessionsWeekendHappyHourEvent',
            dict(accountNumber=api['config']['account_id'],eventCode=replacement['code']),expected_event_id=replacement['id'])
        try:
            final=dict_from_catalogue(refresh_octopus_catalogue(api))
            _provider_joined(final['booked'],replacement)
            if any(str(e.get('id'))==str(old_live['id']) for e in final['booked']):
                raise ValueError('old_event_still_joined')
        except Exception:
            return _pause_transaction(token,base_url,attempt,'uncertain_booking',
                'Replacement outcome is not confirmed by Octopus. Do not retry or restore automatically until the provider is checked.')
        _persist_attempt(token,base_url,attempt,'completed')
        ha_service(token,base_url,'homeassistant','update_entity',dict(entity_id='sensor.agile_happy_hours_selector'))
        return dict(state='completed',reason='Replacement is confirmed and the old event is absent.')


def _price_alert(token, base_url, message):
    """Notify only. Cancelling is never automatic: refunds are unverified."""
    try:
        ha_service(token,base_url,'persistent_notification','create',dict(
            notification_id='agile_happy_hours_token_price',title='Happy Hour cost more tokens than justified',message=message))
    except Exception:
        pass


def _observation_alert(obs):
    price=obs.get('price')
    if not isinstance(price,int):
        return None
    limit=obs.get('max_justified_tokens')
    bound=obs.get('bound_used')
    if isinstance(limit,int) and price>limit:
        return (f"Octopus debited {price} tokens for the Happy Hour {obs.get('label') or obs.get('code')}, "
                f"but the modelled saving only justified {limit}. The booking was kept (cancellation refunds are unverified); "
                "check it in the Octopus app.")
    if isinstance(bound,int) and price>bound:
        return (f"Octopus debited {price} tokens for the Happy Hour {obs.get('label') or obs.get('code')}, "
                f"above the {bound}-token bound used to score it. The booking was kept; check it in the Octopus app.")
    return None


def record_booking_debit(token, base_url, selected, booked_offer, balance_before, balance_after, path=None):
    """Store the provider debit for this weekend; alert if it exceeds the score."""
    drop=int(balance_before)-int(balance_after)
    obs=dict(weekend=weekend_key(booked_offer['start']),event_id=str(booked_offer.get('id')),code=booked_offer.get('code'),
             label=label(booked_offer),start=booked_offer.get('start'),balance_before=int(balance_before),balance_after=int(balance_after),
             bound_used=token_cost(booked_offer),bound_source=booked_offer.get('token_cost_source'),
             max_justified_tokens=selected.get('max_justified_tokens'),observed_at=stamp(time.time()))
    if drop>0:
        obs.update(status='observed',price=drop)
    else:
        obs.update(status='pending',reason='Balance not yet debited when rechecked after booking.')
    try:
        store=load_price_store(path)
        store['observations'].append(obs)
        save_price_store(store,path)
    except Exception as exc:
        _price_alert(token,base_url,'A Happy Hour was booked but its token debit could not be saved ('+type(exc).__name__+
                     f'). Balance {balance_before} -> {balance_after}. Automatic pricing for this weekend stays at the worst-case bound.')
    message=_observation_alert(obs)
    if message:
        _price_alert(token,base_url,message)
    return obs


def reconcile_pending_debits(store, catalogue, now):
    """Resolve bookings whose debit had not posted when first rechecked."""
    changed=[]
    booked_ids={str(e.get('id')) for e in catalogue.get('booked',[])}
    balance=catalogue.get('balance')
    if not isinstance(balance,int) or isinstance(balance,bool):
        return changed
    for obs in store.get('observations',[]):
        if not isinstance(obs,dict) or obs.get('status')!='pending' or obs.get('event_id') not in booked_ids:
            continue
        before=obs.get('balance_before')
        if isinstance(before,int) and balance<before:
            obs.update(status='observed',price=before-balance,reconciled_late=True,observed_at=stamp(now),
                       note='Late debit; tokens earned in between would make this an underestimate.')
            changed.append(obs)
    return changed


def restore_old_booking(api, old, booked, available, balance, *, authorize):
    """Restore only with a known price, legal live offer, budget and binding."""
    if any(str(e.get('id'))==str(old.get('id')) for e in booked):
        try:
            _provider_joined(booked,old)
            return True
        except ValueError:
            return False
    try:
        offer=_provider_offer(available,old,booked,balance,time.time())
        authorize()
    except Exception:
        return False
    result=octopus_mutation(api,'bookSavingSessionsWeekendHappyHourEvent',
        dict(accountNumber=api['config']['account_id'],eventCode=offer['code']),expected_event_id=offer['id'])
    if result is None:
        return False
    try:
        final=dict_from_catalogue(refresh_octopus_catalogue(api))
        _provider_joined(final['booked'],old)
        return True
    except Exception:
        return False


def octopus_api_from_storage():
    entries=json.loads(Path('/config/.storage/core.config_entries').read_text())['data']['entries']
    config=next(e['data'] for e in entries if e.get('domain')=='octopus_energy' and e.get('data',{}).get('account_id','').lower().replace('-','_')==ACCOUNT)
    return octopus_api(config)


def dict_from_catalogue(data):
    events=data['events'];joined=data['account']['joinedEvents'];by_id={str(e['id']):e for e in events}
    booked=[dict(id=e['eventId'],code=(by_id.get(str(e['eventId'])) or {}).get('code'),start=e['startAt'],end=e['endAt'],event_type=e['eventType']) for e in joined if e.get('eventType')=='WEEKEND_HAPPY_HOUR']
    region=(data['account'].get('signedUpMeterPoint') or {}).get('regionId')
    available=[dict(id=e['id'],code=e.get('code'),start=e['startAt'],end=e['endAt'],availability=e.get('capacityStatus'),event_type=e['eventType']) for e in events if e.get('eventType')=='WEEKEND_HAPPY_HOUR' and str(e['id']) not in {str(x['id']) for x in booked} and (not e.get('targetRegion') or any(str(r['regionId'])==str(region) for r in e['targetRegion']))]
    return dict(booked=booked,available=available,balance=int(data['account']['tokenBalance']))


def recommend(states, now, catalogue=None, price_store=None):
    generated=stamp(now)
    result=dict(state='blocked',generated_at=generated,mode='automatic' if on(states,'input_boolean.agile_happy_hours_auto_booking') else 'recommendation',
        booking_ready=False,recommended_events=[],confirmed_events=[],confirmed_happy_hours=[],expected_saving_gbp=0,
        candidates=[],reschedule_candidates=[],reschedule_supported=True,global_optimum_claimed=False,
        coverage_diagnostics={'balance_unit':'raw_tokens','booking_attention':{'needed':False}})
    future=[]
    try:
        if catalogue is None:
            raise ValueError('Authenticated Octopus catalogue unavailable')
        raw_balance=catalogue.get('balance')
        if isinstance(raw_balance,bool) or not isinstance(raw_balance,int) or raw_balance<0:
            raise ValueError('Authenticated Octopus token balance unavailable')
        result.update(balance=raw_balance,catalogue_fetched_at=generated)
        booked=catalogue['booked']
        result['confirmed_happy_hours']=[dict(e,label=label(e)) for e in booked if ts(e['end'])>now-8*86400]
        store=price_store if price_store is not None else load_price_store()
        future=[price_offer(e,raw_balance,store) for e in catalogue['available'] if ts(e.get('start'))>now
            and campaign_policy(e['start'])['campaign']!='outside_known_campaign'
            and e.get('availability') in ('AVAILABLE','LOW') and e.get('code')]
        uncertain=[]
        for event in future:
            try:
                token_cost(event)
            except TokenPriceUnknown:
                uncertain.append(event)
        if uncertain:
            result['coverage_diagnostics'].update(token_price_status='unknown',
                booking_attention={'needed':raw_balance>0,'reason':'Octopus has released Happy Hours but its authenticated API does not yet provide their winter token price. Automatic booking is held; check the provider offer before its cutoff.',
                    'first_start':min(e['start'] for e in uncertain)})
            result.update(state='blocked_token_price',reason='Winter token price is not confirmed by Octopus. Existing bookings are preserved.',
                candidates=[dict(events=[dict(e,label=label(e))],status='token_price_unknown') for e in uncertain])
            return result
        coherent,binding=load_booking_snapshot(states,now)
        iog_deadline_notes=iog_ready_by_overlay(coherent,now)
        coherent[EVENT]={'state':generated,'attributes':{'events':booked,'available_events':future}}
        coherent[BALANCE]={'state':str(raw_balance),'attributes':{}}
        result['coverage_diagnostics']['booking_binding']=binding
        sources=sorted({str(e.get('token_cost_source') or 'legacy_policy') for e in future})
        result['coverage_diagnostics']['token_price_status']=','.join(sources) if future else 'no_future_offers'
        p=build_problem(coherent,now)
        p['issues'].extend(iog_deadline_notes)
        confirmed=[e for e in booked if ts(e['end'])>now and ts(e['start'])<=p['slots'][-1]['end']]
        result['confirmed_events']=[dict(e,label=label(e)) for e in confirmed]
        # Value the same acknowledged 48h physical prefix plus the genuine EV
        # tariff tail in every case. All required EV deadlines must be met.
        try:
            baseline=evaluate(p,confirmed)
        except ValueError as exc:
            if str(exc) not in ('Thermal counterfactual infeasible; retain existing plan','Thermal terminal inventory cannot be matched'):
                raise
            p['retain_live_hot_water']=True
            p['issues'].append('The exact acknowledged hot-water schedule is retained in every comparison.')
            baseline=evaluate(p,confirmed)
        bank_per_hour=value(states,'input_number.agile_happy_hours_bank_value_gbp',.25)
        learned=learned_tokens_per_hour(store)
        bounds=[token_cost(e) for e in future if e.get('token_cost_source') in (WORST_CASE_SOURCE,OBSERVED_DEBIT_SOURCE)]
        if learned:
            reserve=reserve_value_per_token(bank_per_hour,learned,'learned_median_observed')
        else:
            reserve=reserve_value_per_token(bank_per_hour,max(bounds) if bounds else max(raw_balance,1),'current_worst_case_bound')
        min_save=value(states,'input_number.agile_happy_hours_minimum_saving_gbp',.1)
        result['coverage_diagnostics']['token_price_learning']=dict(
            learned_tokens_per_hour=learned,reference_tokens_per_hour=reserve['reference_tokens_per_hour'],
            gbp_per_token=round(reserve['gbp_per_token'],4),reference_basis=reserve['basis'],
            observations=len([o for o in store.get('observations',[]) if isinstance(o,dict) and o.get('status')=='observed']),
            pending=len([o for o in store.get('observations',[]) if isinstance(o,dict) and o.get('status')=='pending']),
            weekend_prices={e['price_weekend']:dict(tokens=token_cost(e),source=e['token_cost_source']) for e in future if e.get('price_weekend')})
        result.update(horizon_end=stamp(p['slots'][-1]['end']),baseline_cost_gbp=round(baseline['cost_p']/100,3),
            load_assumptions=p['issues']+['Balance and booking costs use raw provider tokens.',reserve['basis']],
            bank_value_per_hour_gbp=round(bank_per_hour,3),appliance_base_removed_kwh=round(p['appliance_removed'],3),
            search_method='bounded physical prefix with validated seven-day EV allocation and separately priced EV tariff tail',
            limitations=['The post-prefix tail values EV tariff load only, not seven days of whole-home battery, solar or hot-water flexibility.',
                'Space-heating comfort and fixed hot-water protections are preserved. No global optimum is claimed.',
                'Per-car electrical envelopes are nonadditive; shared EV site load is counted once.'])
        result['coverage_diagnostics'].update(coupled_until=result['horizon_end'],ev_tariff_until=stamp(baseline['ev_tariff_horizon_end']),
            ev_tail_cost_p=round(baseline['ev_tail_cost_p'],4),bank_value_per_token_gbp=reserve['gbp_per_token'],all_required_ev_energy_proved=True)
        result['reschedule_supported']=all(e.get('code') for e in confirmed)
        no_book=evaluate(p,[]) if confirmed else baseline
        result.update(confirmed_saving_gbp=round((no_book['cost_p']-baseline['cost_p'])/100,3),
            confirmed_free_import_kwh=baseline['free_import_kwh'],confirmed_loads=baseline['components'],suggested_jobs=baseline['suggested_jobs'],
            shifted_load_slots=[dict(start=stamp(s['start']),end=stamp(s['end']),
                before_kwh=round(no_book['loads'][i]+max(no_book['trace'][i]['battery_ac_kwh'],0),4),
                after_kwh=round(baseline['loads'][i]+max(baseline['trace'][i]['battery_ac_kwh'],0),4),
                battery_shift_kwh=round(max(baseline['trace'][i]['battery_ac_kwh'],0)-max(no_book['trace'][i]['battery_ac_kwh'],0),4),
                ev_shift_kwh=round(baseline['profiles']['ev_site'][i]-no_book['profiles']['ev_site'][i],4),
                hot_water_shift_kwh=round(baseline['profiles']['hot_water'][i]-no_book['profiles']['hot_water'][i],4)) for i,s in enumerate(p['slots'])],
            shifted_load_basis='Estimated bounded counterfactual; not dispatched device schedules')
        if not future:
            result.update(state='booked' if confirmed else 'waiting',reason='Confirmed bookings preserved; no new Happy Hours currently offered.' if confirmed else 'No future Happy Hours are currently offered by Octopus.')
            return result
        if not raw_balance:
            result.update(state='waiting_tokens',reason='No unspent provider tokens are available. Existing bookings are preserved.')
            return result
        if go_max_active(states):
            windows,readable=iog_dispatch_windows(states)
            excluded=[dict(id=e.get('id'),start=e.get('start'),reason=go_max_cheap_conflict(states,e,windows))
                      for e in future if go_max_cheap_conflict(states,e,windows)]
            result['coverage_diagnostics']['go_max_filter']=dict(excluded_events=excluded,dispatch_windows=len(windows),
                dispatch_data_readable=readable,rule='Day-rate hours only; no overlap with 23:30-05:30 UK or a planned/started dispatch.')
            future=[e for e in future if not go_max_cheap_conflict(states,e,windows)]
        too_close=[e for e in future if ts(e['start'])-now<RESCHEDULE_MIN_LEAD_SECONDS]
        if too_close:
            result['coverage_diagnostics']['booking_attention']={'needed':True,
                'reason':'An offered Happy Hour is inside the automatic booking safety cutoff. Check Octopus before its five-minute provider cutoff if you still want to book it.',
                'first_start':min(e['start'] for e in too_close)}
        uncovered=[e for e in future if ts(e['end'])>p['slots'][-1]['end']]
        if uncovered:
            first=min(ts(e['start']) for e in future)
            result['coverage_diagnostics'].update(available_events_beyond_thermal_horizon=[dict(id=e['id'],start=e['start'],end=e['end']) for e in uncovered],
                booking_attention={'needed':first-now<=86400,'reason':'Happy Hours cannot yet be compared because some offered windows exceed the available physical forecast. Check before the booking cutoff.','first_start':stamp(first)})
            result.update(state='waiting_forecast',reason='Waiting for physical forecasts covering all offered hours; existing bookings are preserved.')
            return result
        offered=[e for e in future if legal_event(e,booked,now)['ok']]
        for combo in [(e,) for e in offered]+list(combinations(offered,2)):
            if not budget_affordable(list(combo),raw_balance):
                continue
            joined=list(booked);valid=True
            for event in combo:
                if not legal_event(event,joined,now)['ok']:
                    valid=False;break
                joined.append(event)
            if not valid:
                continue
            selected=[s for s in p['slots'] if any(ts(e['start'])<=s['start'] and s['end']<=ts(e['end']) for e in combo)]
            if abs(sum(s['hours'] for s in selected)-len(combo))>1e-6:
                continue
            cost_tokens=token_total(list(combo));row=dict(events=[dict(e,label=label(e)) for e in combo],token_cost=cost_tokens,
                official=all(s['official'] for s in selected))
            if any(s['price']<=0 for s in selected):
                row.update(status='defer',reason='Retain tokens rather than replace zero or negative import prices.',saving_gbp=0,score_gbp=0)
            else:
                try:
                    trial=evaluate(p,list(confirmed)+list(combo))
                    saving=(baseline['cost_p']-trial['cost_p'])/100
                    justified=max_justified_tokens(saving,min_save,reserve['gbp_per_token'],token_total(list(combo[1:])))
                    row['events'][0]['max_justified_tokens']=justified
                    row.update(status='evaluated',saving_gbp=round(saving,3),score_gbp=round(saving-cost_tokens*reserve['gbp_per_token'],3),
                        token_value_gbp=round(cost_tokens*reserve['gbp_per_token'],3),max_justified_tokens=justified,
                        price_sources=[e.get('token_cost_source') or 'legacy_policy' for e in combo],
                        shifted_loads=trial['components'],free_import_kwh=trial['free_import_kwh'],suggested_jobs=trial['suggested_jobs'],
                        terminal_battery_kwh=round(trial['terminal_battery_kwh'],3),terminal_tank_c=round(trial['terminal_tank_c'],2),
                        ev_tail_cost_p=round(trial['ev_tail_cost_p'],4))
                except ValueError as exc:
                    row.update(status='infeasible',reason=str(exc),saving_gbp=0,score_gbp=0)
            result['candidates'].append(row)
        eligible=[r for r in result['candidates'] if r['status']=='evaluated' and r['score_gbp']>=min_save]
        result['reschedule_candidates']=reschedule_options(p,confirmed,future,raw_balance,reserve['gbp_per_token'],min_save)
        replacements=[r for r in result['reschedule_candidates'] if r['status']=='evaluated' and r['score_gbp']>=min_save]
        best=max(eligible,key=lambda r:(r['score_gbp'],-r['token_cost'])) if eligible else None
        if best and (not replacements or best['score_gbp']>=replacements[0]['score_gbp']):
            result.update(state='recommend',booking_ready=True,recommended_events=best['events'],expected_saving_gbp=best['saving_gbp'],
                price_basis='official' if best['official'] else 'forecast',suggested_jobs=best.get('suggested_jobs',[]),
                reason='Recommend '+', '.join(e['label'] for e in best['events'])+f"; modeled saving £{best['saving_gbp']:.2f}, cost {best['token_cost']} provider tokens"
                    +(' (worst case: whole balance; real debit is learned after booking)' if WORST_CASE_SOURCE in best.get('price_sources',[]) else '')+'.')
        elif replacements:
            best=replacements[0]
            result.update(state='reschedule',booking_ready=True,reschedule_plan=best,recommended_events=[best['replacement_event']],expected_saving_gbp=best['saving_gbp'],
                reason='A replacement has a higher bounded whole-horizon score; fresh token-price, joined-event and generation checks are required before cancellation.')
        else:
            result.update(state='booked' if confirmed else 'defer',reason='Existing bookings preserved; no eligible booking improves the covered whole-horizon score after token opportunity value.')
        result['evaluated_at']=generated
    except (ValueError,KeyError,TypeError) as exc:
        result['coverage_diagnostics']['block_reason_code']=str(exc)
        first=min((ts(e['start']) for e in future),default=0)
        result['coverage_diagnostics']['booking_attention']={'needed':bool(first and first-now<=86400 and result.get('balance',0)>0),
            'reason':'Automatic Happy Hours booking is blocked by incomplete, changed or unverified planning inputs. Check the selector before the provider cutoff.',
            'first_start':stamp(first) if first else None}
        result['reason']='Waiting for a coherent acknowledged plan and complete booking comparison. Existing bookings are preserved.'
    return result


def live_states(token=None,base_url=None):
    # Reuse the deployed authentication helper, but never its file-backed feeds.
    if token is None or base_url is None:
        token,base_url=live_access()
    with urlopen(Request(base_url+'/api/states',headers={'Authorization':' '.join(['Bearer',token])}),timeout=20) as response:
        return {x['entity_id']:x for x in json.load(response)}


def run_reschedule_safely():
    try:
        return run_reschedule()
    except Exception as exc:
        # Only an unfinished transaction indicates a possibly ambiguous
        # external action; an old completed marker must not disable booking.
        try:
            token,base_url=live_access()
            states=live_states(token,base_url)
            attempt=states.get('input_text.agile_happy_hours_reschedule_attempt',{}).get('state','')
            status=states.get('input_text.agile_happy_hours_reschedule_status',{}).get('state','')
            if attempt and attempt not in BAD and status in {
                    'starting','cancelled','uncertain_cancel','uncertain_booking','uncertain_operation','recovery_needed'}:
                pause_reschedule(token,base_url,attempt,'uncertain_operation',
                    'The Happy Hours executor stopped unexpectedly. No automatic retry will occur; inspect joined events and token balance before clearing the attempt marker.')
        except Exception:
            pass
        return dict(state='blocked',reason='Happy Hours executor failed safely: '+type(exc).__name__)


def main():
    if len(sys.argv)>1 and sys.argv[1]=='execute-reschedule':
        print(json.dumps(run_reschedule_safely(),separators=(',',':'),allow_nan=False))
        return
    try:
        raw=octopus_catalogue()
        catalogue={k:v for k,v in raw.items() if k!='api'}
        store=load_price_store()
        changed=reconcile_pending_debits(store,catalogue,time.time())
        if changed:
            save_price_store(store)
            alerts=[m for m in (_observation_alert(o) for o in changed) if m]
            if alerts:
                token,base_url=live_access()
                for m in alerts:
                    _price_alert(token,base_url,m)
        result=recommend(live_states(),time.time(),catalogue,store)
    except Exception as exc:
        # Never expose auth values or raw HTTP response bodies.
        result=dict(state='blocked',generated_at=stamp(time.time()),booking_ready=False,recommended_events=[],reason='Live input fetch failed: '+type(exc).__name__)
    print(json.dumps(result,separators=(',',':'),allow_nan=False))

if __name__=='__main__': main()
