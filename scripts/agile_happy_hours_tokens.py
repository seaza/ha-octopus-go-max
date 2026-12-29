"""Explicit Happy Hours token arithmetic and conservative booking policy.

No network, Home Assistant, credential, device or provider operations occur
in this module.  A caller must obtain and authenticate its own catalogue and
must never label an inferred token price as an authenticated provider quote.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import os
import statistics
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("Europe/London")
LEGACY_END = datetime(2026, 11, 2, 0, 0, tzinfo=LOCAL)
WINTER_END = datetime(2027, 2, 15, 0, 0, tzinfo=LOCAL)
MINIMUM_BOOKING_LEAD_SECONDS = 15 * 60
MAX_HOURS_PER_WEEKEND = 2
AUTHENTICATED_QUOTE_SOURCE = "octopus_authenticated_quote"
# Winter (from 2 Nov 2026) Octopus publishes no per-hour token price in its
# API. Two honest substitutes are allowed, each labelled with its basis:
#  - OBSERVED: the tokenBalance drop measured after our own booking that
#    weekend (the provider's actual debit);
#  - WORST_CASE: the whole current raw balance, an upper bound because the
#    provider cannot debit more than the balance it accepts the booking on.
OBSERVED_DEBIT_SOURCE = "observed_weekend_debit"
WORST_CASE_SOURCE = "worst_case_balance_bound"
TRUSTED_SOURCES = (AUTHENTICATED_QUOTE_SOURCE, OBSERVED_DEBIT_SOURCE, WORST_CASE_SOURCE)
PRICE_STORE_PATH = Path("/config/agile_energy_learning/happy_hours_token_prices.json")


class TokenPriceUnknown(ValueError):
    """The applicable provider token price has not been established."""


def _datetime(value: Any) -> datetime:
    if isinstance(value, bool):
        raise ValueError("event_time_invalid")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("event_time_invalid")
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("event_time_invalid") from exc
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("event_time_invalid") from exc
    else:
        raise ValueError("event_time_invalid")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("event_time_timezone_missing")
    return parsed.astimezone(timezone.utc)


def _nonnegative_integer(value: Any, error: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(error)
    return value


def campaign_policy(event_start: Any) -> dict[str, Any]:
    """Describe dated policy, without claiming an offer is actually bookable.

    ``bookable_known`` describes only whether a token price is known from the
    historical campaign policy; it is not proof of an available offer, balance,
    region, timing or capacity.  Winter pricing needs a verified live quote.
    """
    start = _datetime(event_start).astimezone(LOCAL)
    if start < LEGACY_END:
        return {"campaign": "legacy", "bookable_known": True,
                "price_basis": "historical_installed_integration_two_credits_per_hour"}
    if start < WINTER_END:
        return {"campaign": "winter", "bookable_known": False,
                "price_basis": "provider_quote_required"}
    return {"campaign": "outside_known_campaign", "bookable_known": False,
            "price_basis": "unknown"}


def token_cost(event: Mapping[str, Any]) -> int:
    """Return a known positive token cost, never a guessed winter price.

    The optional ``token_cost`` and ``token_cost_source`` are normalized caller
    fields, not proposed GraphQL field names. The exact source label below may
    only be set by a caller that actually obtained and verified the provider's
    authenticated, applicable quote. A label is not itself authentication.
    The currently observed API exposes no token-price field, so winter
    events are priced by ``price_offer`` from an observed weekend debit or
    the worst-case whole-balance bound; both are labelled sources.
    """
    if not isinstance(event, Mapping):
        raise TokenPriceUnknown("event_invalid")
    try:
        campaign = campaign_policy(event.get("start"))["campaign"]
    except ValueError as exc:
        raise TokenPriceUnknown("event_start_invalid") from exc
    if campaign == "outside_known_campaign":
        raise TokenPriceUnknown("campaign_policy_unknown")
    price = event.get("token_cost")
    source = event.get("token_cost_source")
    if price is not None or source is not None:
        if source not in TRUSTED_SOURCES:
            raise TokenPriceUnknown("token_price_untrusted")
        if source != AUTHENTICATED_QUOTE_SOURCE and campaign != "winter":
            raise TokenPriceUnknown("token_price_basis_not_applicable")
        if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
            raise TokenPriceUnknown("token_price_invalid")
        return price
    if campaign == "legacy":
        return 2
    raise TokenPriceUnknown("token_price_unknown_awaiting_provider_quote")


def token_total(events: Sequence[Mapping[str, Any]]) -> int:
    """Sum individually known event prices, propagating unknown-price errors."""
    if not isinstance(events, (list, tuple)):
        raise ValueError("events_invalid")
    return sum(token_cost(event) for event in events)


def budget_affordable(events: Sequence[Mapping[str, Any]], raw_balance: Any) -> bool:
    """Compare known token spend with the provider's raw integer balance."""
    balance = _nonnegative_integer(raw_balance, "token_balance_invalid")
    return token_total(events) <= balance


def reserve_value_per_token(bank_value_per_hour: Any, reference_tokens_per_hour: Any,
                            reference_basis: str = "unspecified") -> dict[str, Any]:
    """Opportunity value of one unspent token, from the user's per-hour value.

    ``bank_value_per_hour`` is the user's value of keeping one Happy Hour for
    a later weekend. Dividing by the tokens an hour is expected to cost later
    gives the value of one token. The reference is the learned (median of
    observed) winter price when one exists; otherwise the caller passes the
    price bound in use now (stationary-price assumption: spending this
    weekend's price forfeits one future hour). No fixed tokens-per-hour
    convention is used.
    """
    if isinstance(bank_value_per_hour, bool):
        raise ValueError("bank_value_invalid")
    try:
        value = float(bank_value_per_hour)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("bank_value_invalid") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError("bank_value_invalid")
    if isinstance(reference_tokens_per_hour, bool):
        raise ValueError("reference_price_invalid")
    try:
        reference = float(reference_tokens_per_hour)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("reference_price_invalid") from exc
    if not math.isfinite(reference) or reference <= 0:
        raise ValueError("reference_price_invalid")
    return {"gbp_per_token": value / reference, "reference_tokens_per_hour": reference,
            "basis": "bank_value_per_hour_divided_by_" + reference_basis + "_tokens_per_hour"}


def weekend_key(event_start: Any) -> str:
    """Local Saturday date identifying the weekend of an event start."""
    return _weekend_start(_datetime(event_start).astimezone(LOCAL).date()).isoformat()


def load_price_store(path: Path | str | None = None) -> dict[str, Any]:
    """Read observed winter debits. Missing file = no observations.

    A present but unreadable or malformed store raises, so callers fail
    closed instead of silently forgetting a learned price.
    """
    target = Path(path) if path is not None else PRICE_STORE_PATH
    if not target.exists():
        return {"version": 1, "observations": []}
    data = json.loads(target.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("observations"), list):
        raise ValueError("token_price_store_invalid")
    return data


def save_price_store(store: Mapping[str, Any], path: Path | str | None = None) -> None:
    target = Path(path) if path is not None else PRICE_STORE_PATH
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(store, indent=1, sort_keys=True))
    os.replace(tmp, target)


def _valid_observation(o: Any) -> bool:
    return (isinstance(o, Mapping) and o.get("status") == "observed"
            and isinstance(o.get("price"), int) and not isinstance(o.get("price"), bool)
            and o["price"] > 0 and isinstance(o.get("weekend"), str))


def observed_price(store: Mapping[str, Any], weekend: str) -> int | None:
    """Latest provider debit observed for this weekend, if any."""
    found = [o for o in store.get("observations", []) if _valid_observation(o) and o["weekend"] == weekend]
    if not found:
        return None
    return sorted(found, key=lambda o: str(o.get("observed_at", "")))[-1]["price"]


def learned_tokens_per_hour(store: Mapping[str, Any]) -> float | None:
    """Median of all observed winter debits per one-hour booking."""
    prices = [o["price"] for o in store.get("observations", []) if _valid_observation(o)]
    return float(statistics.median(prices)) if prices else None


def price_offer(event: Mapping[str, Any], raw_balance: Any, store: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of an offer carrying a labelled token price.

    Authenticated quotes are kept. Legacy-campaign events keep their policy
    price. Winter events use this weekend's observed debit, else the whole
    current balance as a worst-case bound (at least one token, so a zero
    balance is never affordable).
    """
    out = dict(event)
    if out.get("token_cost_source") == AUTHENTICATED_QUOTE_SOURCE:
        return out
    out.pop("token_cost", None); out.pop("token_cost_source", None)
    if campaign_policy(out.get("start"))["campaign"] != "winter":
        return out
    balance = _nonnegative_integer(raw_balance, "token_balance_invalid")
    try:
        week = weekend_key(out.get("start"))
    except ValueError:
        week = None  # not a weekend hour; legal_event rejects it later
    seen = observed_price(store, week) if week else None
    if seen is not None:
        out.update(token_cost=seen, token_cost_source=OBSERVED_DEBIT_SOURCE, price_weekend=week)
    else:
        out.update(token_cost=max(balance, 1), token_cost_source=WORST_CASE_SOURCE, price_weekend=week)
    return out


def max_justified_tokens(saving_gbp: float, minimum_saving_gbp: float, gbp_per_token: float,
                         other_tokens: int = 0) -> int | None:
    """Largest debit for which the booking still clears the minimum score."""
    if gbp_per_token <= 0:
        return None
    return int(math.floor((saving_gbp - minimum_saving_gbp) / gbp_per_token + 1e-9)) - int(other_tokens)


# Christmas Day Happy Hours (Octopus runs them on Fri 25 Dec 2026): provider-published
# WEEKEND_HAPPY_HOUR offers on these dates are eligible even though they are weekdays.
# Each such date is its own booking-limit and price-learning group.
HOLIDAY_HAPPY_HOUR_DATES = frozenset({date(2026, 12, 25)})


def _weekend_start(day):
    if day.weekday() not in (5, 6):
        if day in HOLIDAY_HAPPY_HOUR_DATES:
            return day
        raise ValueError("event_outside_weekend")
    return day - timedelta(days=day.weekday() - 5)


def legal_event(event: Mapping[str, Any], joined: Sequence[Mapping[str, Any]], now: Any) -> dict[str, Any]:
    """Check one offered hour against time, capacity and existing bookings.

    ``joined`` is the authenticated existing Happy Hour list and is never
    mutated. Unknown/invalid booking data is rejected rather than treated as
    an empty list. These conservative limits do not establish token cost.
    """
    if not isinstance(event, Mapping) or not isinstance(joined, (list, tuple)):
        return {"ok": False, "reason": "event_or_joined_list_invalid"}
    try:
        start, end, current = _datetime(event.get("start")), _datetime(event.get("end")), _datetime(now)
        local_start, local_end = start.astimezone(LOCAL), (end - timedelta(microseconds=1)).astimezone(LOCAL)
        weekend = _weekend_start(local_start.date())
        if _weekend_start(local_end.date()) != weekend:
            return {"ok": False, "reason": "event_crosses_weekend"}
        if (end - start).total_seconds() != 3600:
            return {"ok": False, "reason": "event_not_one_hour"}
        if (start - current).total_seconds() < MINIMUM_BOOKING_LEAD_SECONDS:
            return {"ok": False, "reason": "booking_lead_under_15_minutes"}
        if campaign_policy(start)["campaign"] == "outside_known_campaign":
            return {"ok": False, "reason": "campaign_policy_unknown"}
        if event.get("event_type") != "WEEKEND_HAPPY_HOUR":
            return {"ok": False, "reason": "event_type_not_happy_hour"}
        if event.get("availability") not in ("AVAILABLE", "LOW") or not event.get("code") or event.get("id") in (None, ""):
            return {"ok": False, "reason": "offer_unavailable_or_missing_identity"}
        count = 0
        for existing in joined:
            if not isinstance(existing, Mapping):
                return {"ok": False, "reason": "joined_event_invalid"}
            if existing.get("event_type") not in (None, "WEEKEND_HAPPY_HOUR"):
                continue
            old_start, old_end = _datetime(existing.get("start")), _datetime(existing.get("end"))
            if old_end <= old_start or existing.get("id") in (None, ""):
                return {"ok": False, "reason": "joined_event_invalid"}
            if str(existing.get("id")) == str(event.get("id")):
                return {"ok": False, "reason": "event_already_joined"}
            old_day = old_start.astimezone(LOCAL).date()
            if (old_day.weekday() in (5, 6) or old_day in HOLIDAY_HAPPY_HOUR_DATES) and _weekend_start(old_day) == weekend:
                count += 1
            if start < old_end and old_start < end:
                return {"ok": False, "reason": "overlaps_existing_booking"}
        if count >= MAX_HOURS_PER_WEEKEND:
            return {"ok": False, "reason": "weekend_booking_limit_reached", "booked_this_weekend": count}
        return {"ok": True, "reason": "eligible_subject_to_provider_and_known_token_price",
                "booked_this_weekend": count, "weekend_start": weekend.isoformat()}
    except (ValueError, OverflowError):
        return {"ok": False, "reason": "event_or_joined_time_invalid"}
