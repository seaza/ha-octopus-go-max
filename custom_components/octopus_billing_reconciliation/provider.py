#!/usr/bin/env python3
"""Read and retain the Octopus account's revisable Go Max cost estimates."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo


UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
FIRST_DAY = date(2026, 11, 19)
POLL_DAYS = 7
INTERVAL = timedelta(minutes=30)
REQUEST_WINDOW = 12 * INTERVAL
TARIFF_PREFIX = "E-1R-IOG-SMB-"
API_URL = "https://api.octopus.energy/v1/graphql/"
CACHE_VERSION = 1
KINDS = ("home_low", "home_standard", "ev_low", "ev_standard")
BAND_ALIASES = {
    "HOME_LOW_RATE": "home_low",
    "HOME_STANDARD_RATE": "home_standard",
    "EV_LOW_RATE": "ev_low",
    "EV_STANDARD_RATE": "ev_standard",
    "ECO7_NIGHT": "home_low",
    "ECO7_DAY": "home_standard",
    "EV_DEVICE_OFF_PEAK": "ev_low",
    "EV_DEVICE_PEAK": "ev_standard",
}

AUTH_QUERY = """
mutation Authenticate($apiKey: String!) {
  obtainKrakenToken(input: {APIKey: $apiKey}) { token }
}
"""
MEASUREMENT_QUERY = """
query ReadImport($account: String!, $supply: String!, $start: DateTime!,
                 $end: DateTime!, $after: String) {
  account(accountNumber: $account) {
    properties {
      measurements(first: 12, after: $after, startAt: $start, endAt: $end,
                   timezone: "Europe/London", utilityFilters: [{electricityFilters: {
                     marketSupplyPointId: $supply, readingFrequencyType: THIRTY_MIN_INTERVAL,
                     readingDirection: CONSUMPTION, readingQuality: ACTUAL
                   }}]) {
        edges {
          node {
            value unit
            ... on IntervalMeasurementType {
              startAt endAt readAt source durationInSeconds
              metaData {
                utilityFilters { ... on ElectricityFiltersOutput { readingQuality } }
                statistics {
                  type label value
                  costInclTax { estimatedAmount costCurrency pricePerUnit { amount unit } }
                }
              }
            }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


class SafeError(Exception):
    """An intentionally sanitized diagnostic suitable for a local report."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward credentials or tokens even if the provider redirects.
        return None


@dataclass(**{"frozen": True})
class Agreement:
    tariff: str
    start: datetime
    end: datetime | None

    def covers(self, start: datetime, end: datetime) -> bool:
        return self.start <= start and (self.end is None or end <= self.end)


@dataclass(**{"frozen": True})
class Account:
    api_key: str = field(repr=False)
    number: str = field(repr=False)
    supply: str = field(repr=False)
    agreements: tuple[Agreement, ...]


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_instant(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp must include a UTC offset")
    return result.astimezone(UTC)


def windows(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, LONDON).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time.min, LONDON).astimezone(UTC)
    return start, end


def decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and result >= 0 else None
    except InvalidOperation:
        return None


def decimal_string(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f") if value else "0"


def read_account(config: Path) -> Account:
    """Read the enabled integration and resident import agreement without echoing them."""
    try:
        entries = json.loads((config / ".storage/core.config_entries").read_text())["data"]["entries"]
        enabled = [
            entry["data"] for entry in entries
            if entry.get("domain") == "octopus_energy" and not entry.get("disabled_by")
            and (entry.get("data") or {}).get("api_key")
        ]
        if len(enabled) != 1:
            raise SafeError("expected_one_enabled_octopus_account")
        entry = enabled[0]
        account_number = entry["account_id"]
        if not re.fullmatch(r"A-[A-Za-z0-9]{6,16}", account_number):
            raise SafeError("octopus_account_format_unrecognized")
        account_path = config / ".storage" / f"octopus_energy.{account_number}_account"
        account = json.loads(account_path.read_text())["data"]
        supplies = []
        for point in account["electricity_meter_points"]:
            agreements = tuple(
                Agreement(row["tariff_code"], parse_instant(row["start"]),
                          parse_instant(row["end"]) if row.get("end") else None)
                for row in point.get("agreements", [])
                if (row.get("tariff_code") or "").startswith(TARIFF_PREFIX)
            )
            if not agreements or not any(
                meter.get("is_export") is False for meter in point.get("meters", [])
            ):
                continue
            supplies.append((point["mpan"], agreements))
        if len(supplies) != 1:
            raise SafeError("expected_one_intelligent_go_max_import_supply")
        supply, agreements = supplies[0]
        if not re.fullmatch(r"[0-9]{13}", supply):
            raise SafeError("octopus_import_supply_format_unrecognized")
        return Account(entry["api_key"], account_number, supply, agreements)
    except (OSError, ValueError, TypeError, KeyError):
        raise SafeError("octopus_integration_configuration_unavailable") from None


class OctopusClient:
    def __init__(self, account: Account):
        self.account = account
        self._opener = build_opener(NoRedirect)
        self._token: str | None = None

    def graphql(self, query: str, variables: dict) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"JWT {self._token}"
        request = Request(API_URL, headers=headers, method="POST",
                          data=json.dumps({"query": query, "variables": variables}).encode())
        try:
            with self._opener.open(request, timeout=10) as response:
                payload = json.load(response, parse_float=Decimal)
        except HTTPError as error:
            raise SafeError(f"provider_http_{error.code}") from None
        except (URLError, OSError, ValueError):
            raise SafeError("provider_request_failed") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise SafeError("provider_response_unavailable")
        if payload.get("errors"):
            raise SafeError("provider_query_failed")
        return payload["data"]

    def authenticate(self) -> None:
        data = self.graphql(AUTH_QUERY, {"apiKey": self.account.api_key})
        token = (data.get("obtainKrakenToken") or {}).get("token")
        if not isinstance(token, str) or not token or not token.isascii():
            raise SafeError("provider_authentication_failed")
        self._token = token

    def measurements(self, start: datetime, end: datetime) -> list[dict]:
        records = []
        cursor = None
        for _ in range(4):
            data = self.graphql(MEASUREMENT_QUERY, {
                "account": self.account.number, "supply": self.account.supply,
                "start": iso(start), "end": iso(end), "after": cursor,
            })
            account = data.get("account") or {}
            properties = account.get("properties")
            if not isinstance(properties, list) or not properties:
                raise SafeError("provider_measurements_unavailable")
            connections = [prop.get("measurements") for prop in properties]
            if not all(isinstance(conn, dict) and isinstance(conn.get("edges"), list)
                       for conn in connections):
                raise SafeError("provider_measurements_unavailable")
            records.extend(
                edge["node"] for conn in connections for edge in conn["edges"]
                if isinstance(edge, dict) and isinstance(edge.get("node"), dict)
            )
            unexhausted = [
                (conn.get("pageInfo") or {}).get("endCursor") for conn in connections
                if (conn.get("pageInfo") or {}).get("hasNextPage")
            ]
            if not unexhausted:
                return records
            if len(unexhausted) != 1 or not unexhausted[0] or unexhausted[0] == cursor:
                break
            cursor = unexhausted[0]
        raise SafeError("provider_measurement_pagination_incomplete")


def band_category(label: str) -> str | None:
    key = re.sub(r"[^A-Z0-9]+", "_", label.upper()).strip("_")
    # Legacy SMB display labels can be regional machine identifiers.
    key = re.sub(r"^CONSUMPTION_CHARGE_(.+)_[A-Z]$", r"\1", key)
    return BAND_ALIASES.get(key)


def normalize(node: dict, agreement: Agreement, start: datetime, end: datetime) -> dict | None:
    try:
        row_start, row_end = parse_instant(node["startAt"]), parse_instant(node["endAt"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    kwh = decimal(node.get("value"))
    unit = re.sub(r"[^A-Z]", "", str(node.get("unit") or "").upper())
    if (kwh is None or unit not in {"KWH", "KILOWATTHOUR", "KILOWATTHOURS"}
            or row_start < start or row_end > end or row_end - row_start != INTERVAL
            or int(row_start.timestamp()) % 1800 or not agreement.covers(row_start, row_end)):
        return None

    raw_metadata = node.get("metaData")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    raw_filters = metadata.get("utilityFilters")
    filters = raw_filters if isinstance(raw_filters, dict) else {}
    by_category = {}
    standing = []
    malformed = False
    raw_statistics = metadata.get("statistics")
    for item in raw_statistics if isinstance(raw_statistics, list) else []:
        if not isinstance(item, dict):
            malformed = True
            continue
        kind = item.get("type")
        if kind not in {"CONSUMPTION_COST", "STANDING_CHARGE_COST"}:
            continue
        raw_cost = item.get("costInclTax")
        cost = raw_cost if isinstance(raw_cost, dict) else {}
        pence = decimal(cost.get("estimatedAmount")) if cost.get("costCurrency") == "GBP" else None
        if kind == "STANDING_CHARGE_COST":
            if pence is not None:
                standing.append(pence)
            continue
        label = item.get("label")
        category = band_category(label) if isinstance(label, str) else None
        band_kwh = decimal(item.get("value"))
        if category is None or pence is None or band_kwh is None or category in by_category:
            malformed = True
            continue
        raw_rate = cost.get("pricePerUnit")
        rate = raw_rate if isinstance(raw_rate, dict) else {}
        rate_p_kwh = decimal(rate.get("amount")) if rate.get("unit") == "KILOWATT_HOURS" else None
        by_category[category] = {
            "category": category, "label": label, "kwh": decimal_string(band_kwh),
            "pence": decimal_string(pence), "rate_p_kwh": decimal_string(rate_p_kwh),
        }

    bands = [by_category[category] for category in KINDS if category in by_category]
    allocated_kwh = sum((Decimal(item["kwh"]) for item in bands), Decimal(0))
    # A real zero-kWh interval still requires at least one returned billing band.
    priced = bool(bands and not malformed and abs(allocated_kwh - kwh) <= Decimal("0.001"))
    pence = sum((Decimal(item["pence"]) for item in bands), Decimal(0)) if priced else None
    return {
        "start": iso(row_start), "end": iso(row_end), "meter_kwh": decimal_string(kwh),
        "meter_source": node.get("source"), "reading_quality": filters.get("readingQuality"),
        "read_at": node.get("readAt"), "tariff_code": agreement.tariff,
        "pricing_status": "priced" if priced else "pending",
        "energy_pence": decimal_string(pence),
        "standing_pence": decimal_string(sum(standing, Decimal(0))) if standing else None,
        "bands": bands if priced else [],
    }


def row_payload(row: dict) -> dict:
    return {
        key: value for key, value in row.items()
        if key not in {"first_seen_at", "updated_at", "revision", "prior"}
    }


def upsert(old: dict | None, observed: dict, at: str) -> dict:
    if old is None:
        return {**observed, "first_seen_at": at, "updated_at": at, "revision": 1}
    if old["pricing_status"] == "priced" and observed["pricing_status"] != "priced":
        # Meter data without the corresponding cost metadata cannot replace a prior
        # coherent energy-and-cost row. A later fully priced response can revise it.
        return old
    if row_payload(old) == observed:
        return old
    snapshot = {**row_payload(old), "updated_at": old["updated_at"], "revision": old["revision"]}
    return {
        **observed, "first_seen_at": old["first_seen_at"], "updated_at": at,
        "revision": old["revision"] + 1, "prior": [*old.get("prior", []), snapshot][-4:],
    }


def sum_field(rows: list[dict], name: str) -> str | None:
    values = [Decimal(row[name]) for row in rows if row[name] is not None]
    return decimal_string(sum(values, Decimal(0))) if values else None


def summarize(day: date, rows: list[dict], last_fetched_at: str | None = None) -> dict:
    start, end = windows(day)
    expected = (end - start) // INTERVAL
    priced = [row for row in rows if row["pricing_status"] == "priced"]
    bands = [band for row in priced for band in row["bands"]]
    totals = {
        "meter_kwh": sum_field(rows, "meter_kwh"), "priced_kwh": sum_field(priced, "meter_kwh"),
        "energy_pence": sum_field(priced, "energy_pence"),
        "standing_pence": sum_field(rows, "standing_pence"),
    }
    for category in KINDS:
        amounts = sum((Decimal(band["kwh"]) for band in bands if band["category"] == category), Decimal(0))
        totals[f"{category}_kwh"] = decimal_string(amounts) if priced else None
    return {
        "day": day.isoformat(), "status": "complete" if len(priced) == expected else "pending",
        "window_start": iso(start), "window_end": iso(end),
        "coverage": {"expected": expected, "metered": len(rows), "priced": len(priced)},
        "totals": totals, "intervals": rows, "last_fetched_at": last_fetched_at,
    }


def read_cache(path: Path) -> dict:
    try:
        cache = json.loads(path.read_text())
    except FileNotFoundError:
        return {"version": CACHE_VERSION, "days": {}}
    except (OSError, ValueError):
        raise SafeError("billing_cache_unreadable") from None
    if (not isinstance(cache, dict) or cache.get("version") != CACHE_VERSION
            or not isinstance(cache.get("days"), dict)):
        raise SafeError("billing_cache_format_unrecognized")
    return cache


def write_cache(path: Path, cache: dict) -> None:
    # Keeping the temporary file beside its destination makes replacement atomic.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=f".{path.name}.",
                                         delete=False) as file:
            temporary = Path(file.name)
            json.dump(cache, file, sort_keys=True, separators=(",", ":"), allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def query_days(today: date, cache: dict, pinned: date | None = None) -> list[date]:
    if pinned is not None:
        if pinned < FIRST_DAY or pinned > today:
            raise SafeError("requested_day_outside_go_max_window")
        return [pinned]
    start = max(FIRST_DAY, today - timedelta(days=POLL_DAYS - 1))
    days = [start + timedelta(days=offset) for offset in range((today - start).days + 1)]
    if FIRST_DAY < start and cache["days"].get(FIRST_DAY.isoformat(), {}).get("status") != "complete":
        days.insert(0, FIRST_DAY)
    return days


def refresh_cache(cache: dict, config: Path, now: datetime, pinned: date | None = None) -> None:
    now = now.astimezone(UTC)
    at = iso(now)
    days = query_days(now.astimezone(LONDON).date(), cache, pinned)
    errors = []
    completed_request = False
    changed = False
    for day in days:
        cache["days"].setdefault(day.isoformat(), summarize(day, []))
    try:
        account = read_account(config)
        client = OctopusClient(account)
        client.authenticate()
        for day in days:
            old_day = cache["days"][day.isoformat()]
            rows = {row["start"]: row for row in old_day["intervals"]}
            start, day_end = windows(day)
            end = min(day_end, now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0))
            fetched_at = old_day.get("last_fetched_at")
            cursor = start
            while cursor < end:
                stop = min(end, cursor + REQUEST_WINDOW)
                agreements = [agreement for agreement in account.agreements
                              if agreement.start < stop and (agreement.end is None or agreement.end > cursor)]
                if not agreements:
                    cursor = stop
                    continue
                try:
                    records = client.measurements(cursor, stop)
                except SafeError as error:
                    # Preserve any intervals already seen this run and all prior data,
                    # then stop on transport/rate errors rather than fanning out retries.
                    errors.append({"day": day.isoformat(), "error": str(error)})
                    break
                completed_request = True
                fetched_at = at
                for node in records:
                    for agreement in agreements:
                        observed = normalize(node, agreement, cursor, stop)
                        if observed is None:
                            continue
                        key = observed["start"]
                        updated = upsert(rows.get(key), observed, at)
                        if updated is not rows.get(key):
                            changed = True
                            rows[key] = updated
                        break
                cursor = stop
            cache["days"][day.isoformat()] = summarize(
                day, [rows[key] for key in sorted(rows)], fetched_at,
            )
            if errors:
                break
    except SafeError as error:
        errors.append({"day": None, "error": str(error)})

    cache.update(generated_at=at, errors=errors, status="degraded" if errors else "ok")
    if completed_request:
        cache["last_success_at"] = at
    if changed:
        cache["last_change_at"] = at


def refresh_from_disk(path: Path, config: Path, now: datetime | None = None,
                      pinned: date | None = None) -> dict:
    """Refresh under the same advisory lock used by the command-line entry point."""
    lock = path.with_name(f".{path.name}.lock")
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SafeError("billing_refresh_already_running") from None
        cache = read_cache(path)
        refresh_cache(cache, config, now or datetime.now(UTC), pinned)
        write_cache(path, cache)
    return cache


def report(cache: dict, day: date | None = None) -> dict:
    days = cache["days"]
    if day is None:
        complete = [key for key, item in days.items() if item["status"] == "complete"]
        metered = [key for key, item in days.items() if item["coverage"]["metered"]]
        day = date.fromisoformat(max(complete or metered or days)) if days else FIRST_DAY
    selected = days.get(day.isoformat(), summarize(day, []))
    return {
        **selected, "day_status": selected["status"], "version": CACHE_VERSION,
        "status": cache.get("status", "pending"), "generated_at": cache.get("generated_at"),
        "last_success_at": cache.get("last_success_at"), "last_change_at": cache.get("last_change_at"),
        "errors": cache.get("errors", []), "days": days,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    refresh = subcommands.add_parser("refresh")
    refresh.add_argument("--config-dir", type=Path, default=Path("/config"))
    refresh.add_argument("--as-of", type=parse_instant)
    for subcommand in (refresh, subcommands.add_parser("report")):
        subcommand.add_argument("--cache", type=Path, default=Path("/config/agile_octopus_billing_cache.json"))
        subcommand.add_argument("--day", type=date.fromisoformat)
    args = parser.parse_args()

    try:
        if args.command == "refresh":
            cache = refresh_from_disk(args.cache, args.config_dir, args.as_of, args.day)
        else:
            cache = read_cache(args.cache)
        print(json.dumps(report(cache, args.day), separators=(",", ":"), allow_nan=False))
        return 0
    except (SafeError, OSError, ValueError, KeyError, TypeError) as error:
        # The payload and exception bodies can include account or device identifiers.
        code = str(error) if isinstance(error, SafeError) else "billing_refresh_or_report_failed"
        print(json.dumps({"status": "error", "error": code}, separators=(",", ":")))
        return 1


if __name__ == "__main__":
    sys.exit(main())
