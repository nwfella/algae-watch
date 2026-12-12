#!/usr/bin/env python3
"""AlgaeWatch Phase 1 collector.

Builds data/algaewatch_data.json from exclusively official U.S. federal
sources. Python standard library only (target Python 3.11+).
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBE_DIR = REPO_ROOT / "_probe"
OUT_PATH = REPO_ROOT / "data" / "algaewatch_data.json"

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
APP_UA = "(algaewatch/1.0)"

# The single documented exception to the .gov-only rule (USGS + EPA + NGWMN joint).
GOV_EXCEPTION = "www.waterqualitydata.us"

# Freshness budgets in hours (SPEC.md §9 / PHASE1_BRIEF.md #7).
SOURCES = [
    {
        "id": "cyan",
        "name": "NOAA CoastWatch CyAN (2 km science-quality)",
        "url": "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPN20S3ASCIDINEOF2kmDaily.csv",
        "agency": "NOAA",
        "freshness_budget_hours": 72,  # <= 3 days
    },
    {
        "id": "nrt",
        "name": "NOAA CoastWatch VIIRS near-real-time chlorophyll (9 km)",
        "url": "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPN20VIIRSDINEOFDaily.csv",
        "agency": "NOAA",
        "freshness_budget_hours": 120,  # <= 5 days (measured lag ~3.7 d)
    },
    {
        "id": "wqp",
        "name": "Water Quality Portal (USGS + EPA) lab cyanotoxins",
        "url": "https://www.waterqualitydata.us/data/Result/search",
        "agency": "USGS + EPA",
        "freshness_budget_hours": 1080,  # <= 45 days
    },
    {
        "id": "usgs",
        "name": "USGS Water Data OGC API",
        "url": "https://api.waterdata.usgs.gov/ogcapi/v0/collections/latest-continuous/items",
        "agency": "USGS",
        "freshness_budget_hours": 168,  # <= 7 days
    },
    {
        "id": "nws",
        "name": "NWS active alerts (api.weather.gov)",
        "url": "https://api.weather.gov/alerts/active",
        "agency": "NOAA / NWS",
        "freshness_budget_hours": 24,  # <= 24 h
    },
]

# Two satellite layers, deliberately kept separate because they trade resolution
# against freshness. Measured 2026-09-14 on NOAA CoastWatch ERDDAP:
#   sq2km  science-quality, 2 km, newest 2026-09-03 -> 11.7 days behind
#   nrt9km near-real-time,  9 km, newest 2026-09-11 ->  3.7 days behind
# The 2 km product is the MAIN layer: at 9 km a small inland lake is one pixel or
# none, which is exactly what CyAN-style inland monitoring exists to avoid.
# Neither is "live" in the browser: ERDDAP sends no CORS header, so both must be
# baked server-side by the refresh job.
SAT_DATASETS = [
    {
        "id": "sq2km",
        "source_id": "cyan",
        "dataset_id": "noaacwNPPN20S3ASCIDINEOF2kmDaily",
        "res_km": 2,
        "kind": "science_quality",
        "label": "VIIRS + OLCI science-quality, 2 km",
        "short": "2 km science-quality",
        "url": "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPN20S3ASCIDINEOF2kmDaily.csv",
    },
    {
        "id": "nrt9km",
        "source_id": "nrt",
        "dataset_id": "noaacwNPPN20VIIRSDINEOFDaily",
        "res_km": 9,
        "kind": "near_real_time",
        "label": "VIIRS near-real-time, 9 km",
        "short": "9 km near-real-time",
        "url": "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPN20VIIRSDINEOFDaily.csv",
    },
]

# The layer the map opens on and the only one with anomaly baselines.
MAIN_SAT_ID = SAT_DATASETS[0]["id"]
SAT_BY_ID = {s["id"]: s for s in SAT_DATASETS}
BUDGET_HOURS = {s["id"]: s["freshness_budget_hours"] for s in SOURCES}

# Three characteristics are expected to return rows. Anatoxin-a is the one
# legitimately-empty characteristic, so it is declared with expect_zero.
# Names must match WQP's `characteristicname` code list EXACTLY — it is
# case-sensitive and returns HTTP 400 (empty body) for an unknown name.
# Verified 2026-09-11 against https://www.waterqualitydata.us/Codes/characteristicname:
#   'Anatoxin-a' (lowercase final a) is NOT valid; 'Anatoxin-A' is.
WQP_CHARACTERISTICS = {
    "Microcystin": {"expect_zero": False},
    "Cylindrospermopsin": {"expect_zero": False},
    "Saxitoxin": {"expect_zero": False},
    "Anatoxin-A": {"expect_zero": True},
}

USGS_PARAM_CODES = {"32266": "chlorophyll_a_bluegreen", "32267": "phycocyanin"}

# Cached fixtures used by --offline so the pipeline is testable with no network.
# These mirror the live responses captured 2026-09-11.
USGS_SENSORS_CACHED = {
    "features": [
        {
            "properties": {
                "monitoring_location_id": "USGS-01670209",
                "parameter_code": "32266",
                "time": "2025-01-14T17:30:00+00:00",
                "value": "3.18",
                "unit_of_measure": "ug/l",
            },
            "geometry": {"coordinates": [-77.89483611111112, 38.13868333333333]},
        },
        {
            "properties": {
                "monitoring_location_id": "USGS-01670310",
                "parameter_code": "32266",
                "time": "2025-01-14T17:30:00+00:00",
                "value": "0.27",
                "unit_of_measure": "ug/l",
            },
            "geometry": {"coordinates": [-77.8861111111111, 38.14083333333333]},
        },
        {
            "properties": {
                "monitoring_location_id": "USGS-01670500",
                "parameter_code": "32266",
                "time": "2025-01-14T17:30:00+00:00",
                "value": "0.34",
                "unit_of_measure": "ug/l",
            },
            "geometry": {"coordinates": [-77.86944444444444, 38.15166666666667]},
        },
        {
            "properties": {
                "monitoring_location_id": "USGS-01670209",
                "parameter_code": "32267",
                "time": "2025-01-14T17:30:00+00:00",
                "value": "0.00",
                "unit_of_measure": "ug/l",
            },
            "geometry": {"coordinates": [-77.89483611111112, 38.13868333333333]},
        },
        {
            "properties": {
                "monitoring_location_id": "USGS-01670144",
                "parameter_code": "32267",
                "time": "2025-01-14T14:15:00+00:00",
                "value": "0.00",
                "unit_of_measure": "ug/l",
            },
            "geometry": {"coordinates": [-77.8811111111111, 38.12527777777778]},
        },
        {
            "properties": {
                "monitoring_location_id": "USGS-016702576",
                "parameter_code": "32267",
                "time": "2025-01-14T19:30:00+00:00",
                "value": "0.00",
                "unit_of_measure": "ug/l",
            },
            "geometry": {"coordinates": [-77.87472222222222, 38.14222222222222]},
        },
    ]
}

USGS_META_CACHED = {
    "USGS-01670209": {"name": "LAKE ANNA NEAR HENRYS POINT NEAR HOLLADAY, VA", "state": "VA", "type": "Lake, Reservoir, Impoundment"},
    "USGS-01670310": {"name": "LAKE ANNA NEAR BUCKERS, VA", "state": "VA", "type": "Lake, Reservoir, Impoundment"},
    "USGS-01670500": {"name": "NORTH ANNA RIVER AT HART CORNER, VA", "state": "VA", "type": "Stream"},
    "USGS-01670144": {"name": "LAKE ANNA NEAR HOLLADAY, VA", "state": "VA", "type": "Lake, Reservoir, Impoundment"},
    "USGS-016702576": {"name": "LAKE ANNA NEAR HENRYS POINT, VA", "state": "VA", "type": "Lake, Reservoir, Impoundment"},
}

NWS_ALERTS_CACHED = [
    {
        "id": "urn:oid:2.49.0.1.840.0.9c9dc90af5845c14c7e36f5a583719b5cff90944.001.1",
        "areaDesc": "Mason; Oceana; Muskegon",
        "sent": "2026-09-11T14:27:00-04:00",
        "event": "Beach Hazards Statement",
        "headline": "Beach Hazards Statement issued September 11 at 2:27PM EDT until September 12 at 8:00PM EDT by NWS Grand Rapids MI",
    },
    {
        "id": "urn:oid:2.49.0.1.840.0.b6a6a52c3c15f3c40e6f90dcb6b58b1e1f8a2c4b.002.1",
        "areaDesc": "Kewaunee; Manitowoc",
        "sent": "2026-09-11T10:00:00-05:00",
        "event": "Beach Hazards Statement",
        "headline": "Beach Hazards Statement issued September 11 at 10:00AM CDT by NWS Green Bay WI",
    },
    {
        "id": "urn:oid:2.49.0.1.840.0.81a69036b8a0d9b1e62b8e33fba6d9218ffb64e2.003.1",
        "areaDesc": "Door; Southern Schoolcraft",
        "sent": "2026-09-11T09:30:00-05:00",
        "event": "Marine Weather Statement",
        "headline": "Marine Weather Statement issued September 11 by NWS Marquette MI",
    },
]

FIPS_TO_STATE = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY", "60": "AS", "66": "GU", "69": "MP", "72": "PR", "78": "VI",
}

ORG_STATE = {
    "OREGONDEQ": "OR",
    "21IOWA_WQX": "IA",
    "21NEB001_WQX": "NE",
    "UMC": "MO",
    "21FLGW_WQX": "FL",
    "21FLTPA_WQX": "FL",
    "21FLSFWM_WQX": "FL",
    "21NC03WQ": "NC",
    "CA_BVR": "CA",
    "MNPCA": "MN",
    "INSTOR_WQX": "IN",
    "EPA_R7_WQX": "MO",
}

ALL_STATES = [
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
]


def allowlist_guard(url: str) -> None:
    """Refuse any host that is not *.gov, with one documented exception.

    Raises ValueError naming the offending host — never a warning.
    """
    host = urllib.parse.urlparse(url).hostname or ""
    if host == GOV_EXCEPTION:
        return
    if host.endswith(".gov"):
        return
    raise ValueError(f"allowlist violation: host '{host}' is not a .gov host")


def iso_to_utc(value: str) -> str:
    """Normalise an ISO-8601 timestamp to a naive UTC string for comparisons."""
    value = value.strip()
    if not value:
        return ""
    value = value.replace("Z", "+00:00")
    if re.search(r"[+-]\d{2}:\d{2}$", value):
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.replace(tzinfo=None).isoformat(timespec="seconds")
    return value


def parse_wqp_date(value: str) -> str:
    """WQP dates are MM-DD-YYYY (or blank). Return YYYY-MM-DD or empty."""
    value = (value or "").strip()
    if not value:
        return ""
    m = re.match(r"^(\d{1,2})-(\d{1,2})-(\d{4})$", value)
    if not m:
        return value
    month, day, year = m.groups()
    return f"{year}-{int(month):02d}-{int(day):02d}"


def parse_numeric(value: str) -> float | None:
    """Parse a lab result into a float, returning None for non-detects/blank.

    Never converts missing data into 0 — and never lets a NaN/inf through.
    ERDDAP returns the literal string 'NaN' for a pixel with no satellite
    retrieval, and float('NaN') parses happily, so an unguarded parser turns
    'no data' into a float nan that only explodes later at json.dumps time.
    """
    value = (value or "").strip()
    if not value:
        return None
    if value.startswith("<") or value.lower() in {"nd", "not detected"}:
        return None
    try:
        num = float(value)
    except ValueError:
        return None
    # num != num catches NaN; the inf comparisons catch both infinities.
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def state_from_site_id(site_id: str) -> str | None:
    for prefix, state in ORG_STATE.items():
        if site_id.startswith(prefix):
            return state
    return None


def state_from_nws(area_desc: str) -> str | None:
    """Best-effort state for an NWS advisory area description."""
    area = (area_desc or "").upper()
    tokens = re.split(r"[;,]|\s+", area)
    county_state = {
        "KEWAUNEE": "WI", "MANITOWOC": "WI", "DOOR": "WI", "SCHOOLCRAFT": "MI",
        "MASON": "MI", "OCEANA": "MI", "MUSKEGON": "MI",
    }
    for token in tokens:
        if token in FIPS_TO_STATE.values():
            return token
    for token in tokens:
        if token in county_state:
            return county_state[token]
    return None


# --- transient-failure policy ------------------------------------------------
# The daily refresh fires at 08:00 PT, which is also when CoastWatch reloads its
# ERDDAP datasets: during a reload a dataset drops out of the catalog and every
# request for it answers HTTP 404 "Currently unknown datasetID", then the SAME
# URL is 200 again a minute later. Windows DNS also blips during the morning
# catch-up burst (Errno 11001 getaddrinfo failed). Measured 2026-09-24..29: four
# of six scheduled runs died on one of those and left the live site a day stale.
# Neither is a data problem, so both are retried. A genuine client error is
# NEVER retried: WQP answers an unknown characteristicName with a bare HTTP 400
# and an empty body, and that must keep failing loudly on the first attempt.
#
# 2026-09-30: widened after a live 502/503 sweep showed the ERDDAP reload window
# outlasting the old 4-attempt/240 s policy. Three changes, all evidence-driven:
#   * more attempts, longer tail (a reload cycle is ~35 s of active loading but
#     the 502/503 tail around it runs for minutes)
#   * jitter, so a run that fails does not retry in lockstep with the reload
#   * a TOTAL sleep budget across the whole run, because the per-request budget
#     is multiplied by ~182 satellite requests and could otherwise blow the
#     caller's 1200 s collect timeout.
class UpstreamUnavailable(SystemExit):
    """A transient upstream fault survived the whole retry policy.

    Subclasses SystemExit, so an uncaught failure still aborts the run loudly
    with a non-zero exit. Callers that can degrade gracefully - the satellite
    layers, which are redundant with each other - may catch it and carry on
    with partial data instead of taking the whole refresh down.
    """


RETRY_DELAYS = (5.0, 20.0, 60.0, 120.0, 180.0)  # 6 attempts total per request
RETRY_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504, 507, 509})
# Cap the total sleeping so a bad upstream day cannot outlive the caller's
# collect timeout (daily_refresh.py allows 1200 s for the whole collector).
RETRY_BUDGET_SECONDS = 300.0
# ...and cap it AGAIN across every request in the run, so N failing requests
# cannot each spend the per-request budget.
RETRY_TOTAL_BUDGET_SECONDS = 420.0
# +/- this fraction on every delay, so retries do not synchronise into a
# thundering herd against an upstream that is already reloading.
RETRY_JITTER = 0.15
_retry_slept_total = 0.0


def reset_retry_budget() -> None:
    """Zero the run-wide sleep budget (tests, and each top-level collect run)."""
    global _retry_slept_total
    _retry_slept_total = 0.0


def retry_slept_total() -> float:
    return _retry_slept_total


def _retry_after_seconds(exc: urllib.error.HTTPError) -> float | None:
    """Honour a server's Retry-After, in either of its two legal forms."""
    try:
        raw = (exc.headers.get("Retry-After") if exc.headers else None) or ""
    except Exception:  # pragma: no cover - defensive
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except Exception:
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


# --- ERDDAP reload gate ------------------------------------------------------
# CoastWatch ERDDAP runs a periodic LoadDatasets cycle; during it, requests
# answer 502/503 even though `wget` of the same URL succeeds a minute later.
# The server publishes that state on its status page, so we can ask before
# hammering it instead of inferring it from failures:
#
#   "LoadDatasets started 9m 12s ago and finished after 35 seconds."   <- idle
#
# A cycle still running has the same "started ... ago" opening with no
# "finished after" yet. The gate is best-effort by design: a status page we
# cannot read must never block collection that would otherwise have worked.
ERDDAP_HOST = "coastwatch.noaa.gov"
ERDDAP_STATUS_URL = f"https://{ERDDAP_HOST}/erddap/status.html"
ERDDAP_RELOAD_MAX_WAIT = 240.0  # never sleep longer than this per gate call
ERDDAP_RELOAD_POLL = 20.0
# Offline tests flip this off so the gate cannot consume their scripted
# urlopen responses; the parser itself is unit-tested directly.
ERDDAP_RELOAD_GATE = True

_LOAD_START = re.compile(r"LoadDatasets\s+started[^<]*", re.IGNORECASE)


def erddap_load_in_progress(html: str) -> bool:
    """True when ERDDAP reports a LoadDatasets cycle that has not finished."""
    for frag in _LOAD_START.findall(html or ""):
        return not re.search(r"finished\s+after", frag, re.IGNORECASE)
    return False


def erddap_status_html(timeout: int = 20) -> str | None:
    """Best-effort fetch of the ERDDAP status page. Never raises."""
    try:
        req = urllib.request.Request(ERDDAP_STATUS_URL, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None


def erddap_wait_for_reload(max_wait: float = ERDDAP_RELOAD_MAX_WAIT) -> float:
    """Sleep while a LoadDatasets cycle is running. Returns seconds slept."""
    if not ERDDAP_RELOAD_GATE or max_wait <= 0:
        return 0.0
    slept = 0.0
    while slept < max_wait:
        html = erddap_status_html()
        if html is None or not erddap_load_in_progress(html):
            return slept
        nap = min(ERDDAP_RELOAD_POLL, max_wait - slept)
        print(
            f"  ERDDAP dataset reload in progress - waiting {nap:g}s before retrying",
            file=sys.stderr,
        )
        time.sleep(nap)
        slept += nap
    print(
        f"  ERDDAP still reloading after {slept:g}s - proceeding anyway",
        file=sys.stderr,
    )
    return slept



def _error_body(exc: urllib.error.HTTPError) -> str:
    """Read an HTTP error body ONCE - a second read returns nothing."""
    try:
        body = exc.read() or b""
    except Exception:  # pragma: no cover - defensive
        body = b""
    return body.decode("utf-8", errors="replace").strip()[:400] or "(empty response body)"


def http_get(url: str, ua: str = BROWSER_UA, timeout: int = 30) -> bytes:
    """GET with bounded retries on the transient faults these .gov APIs emit.

    Retry delays carry jitter, honour a server's Retry-After, and draw on BOTH a
    per-request and a run-wide sleep budget. A CoastWatch request additionally
    consults ERDDAP's own reload state before sleeping, because during a
    LoadDatasets cycle the 502/503 tail runs for minutes and a fixed backoff
    either gives up too early or spins against a server that told us to wait.
    """
    global _retry_slept_total
    allowlist_guard(url)
    is_erddap = urllib.parse.urlsplit(url).hostname == ERDDAP_HOST
    budget = RETRY_BUDGET_SECONDS
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        retry_after: float | None = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            # Never let an HTTP failure surface without its reason. WQP answers an
            # unknown characteristicName with a bare HTTP 400 and an EMPTY body,
            # which is otherwise indistinguishable from a transient fault.
            detail = _error_body(exc)
            exc_detail = f"HTTP {exc.code} from {url}\n  server said: {detail}"
            exc_retry = exc.code in RETRY_HTTP_CODES or (
                exc.code == 404 and "unknown datasetid" in detail.lower()
            )
            if exc_retry:
                retry_after = _retry_after_seconds(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            exc_detail = f"{type(exc).__name__}: {exc} from {url}"
            exc_retry = isinstance(
                exc, (urllib.error.URLError, TimeoutError, ConnectionError)
            )

        run_left = RETRY_TOTAL_BUDGET_SECONDS - _retry_slept_total
        if not exc_retry or attempt >= attempts - 1 or budget <= 0 or run_left <= 0:
            raise UpstreamUnavailable("fail loudly: " + exc_detail)

        # Ask the upstream what it wants before deciding how long to wait.
        waited = 0.0
        if is_erddap:
            waited = erddap_wait_for_reload(
                max_wait=min(ERDDAP_RELOAD_MAX_WAIT, budget, run_left)
            )
        delay = 0.0 if waited else min(RETRY_DELAYS[attempt], budget, run_left)
        if delay:
            delay *= 1.0 + random.uniform(-RETRY_JITTER, RETRY_JITTER)
        if retry_after is not None:
            delay = max(delay, min(retry_after, run_left))
        # Clamp LAST: jitter and Retry-After can both push a delay past what is
        # left, and the run-wide budget is a hard ceiling (it exists to bound the
        # whole collect, so overshooting it by a jitter fraction per request
        # would defeat the point).
        delay = max(0.0, min(delay, run_left, budget))
        if delay:
            time.sleep(delay)
        spent = waited + delay
        _retry_slept_total += spent
        budget -= spent
        print(
            f"transient upstream failure on attempt {attempt + 1}/{attempts}, "
            f"retrying in {spent:g}s -- {exc_detail.splitlines()[0]}",
            file=sys.stderr,
        )
    raise UpstreamUnavailable(f"fail loudly: retries exhausted for {url}")  # pragma: no cover


def http_get_json(url: str, ua: str = BROWSER_UA) -> object:
    return json.loads(http_get(url, ua).decode("utf-8"))


def load_json(path: Path) -> object:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_wqp_results(offline: bool, now: datetime) -> tuple[list[dict], dict[str, dict]]:
    """Return (result rows, station index)."""
    rows: list[dict] = []
    stations: dict[str, dict] = {}
    rows_per_char: dict[str, int] = {}

    if offline:
        station_path = PROBE_DIR / "habsites.csv"
        if station_path.exists():
            with station_path.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    sid = (row.get("MonitoringLocationIdentifier") or "").strip()
                    if sid:
                        state_code = (row.get("StateCode") or "").strip()
                        stations[sid] = {
                            "name": (row.get("MonitoringLocationName") or "").strip() or sid,
                            "lat": parse_numeric(row.get("LatitudeMeasure")),
                            "lon": parse_numeric(row.get("LongitudeMeasure")),
                            "state": FIPS_TO_STATE.get(state_code, state_from_site_id(sid)),
                            "type": (row.get("MonitoringLocationTypeName") or "").strip() or "Waterbody",
                        }
        for char, cfg in WQP_CHARACTERISTICS.items():
            if cfg["expect_zero"]:
                continue
            path = PROBE_DIR / f"cy_{char}.csv"
            if not path.exists():
                if not cfg["expect_zero"]:
                    raise SystemExit(f"fail loudly: expected WQP {char} rows, but {path} is missing")
                continue
            count = 0
            with path.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    sid = (row.get("MonitoringLocationIdentifier") or "").strip()
                    value = parse_numeric(row.get("ResultMeasureValue"))
                    rows.append(
                        {
                            "site_id": sid,
                            "param": (row.get("CharacteristicName") or char).lower(),
                            "value": value,
                            "unit": (row.get("ResultMeasure/MeasureUnitCode") or "ug/L").strip(),
                            "ts": parse_wqp_date(row.get("ActivityStartDate") or ""),
                            "source_id": "wqp",
                            "method": "lab",
                            "raw_char": (row.get("CharacteristicName") or char).strip(),
                        }
                    )
                    count += 1
            rows_per_char[char] = count
            if count == 0 and not cfg["expect_zero"]:
                raise SystemExit(f"fail loudly: WQP {char} returned 0 rows")
    else:
        # Pull the station index for EVERY characteristic we collect. A single
        # Microcystin-filtered pass leaves sites that only report other toxins
        # with no coordinates and no state.
        for char in WQP_CHARACTERISTICS:
            station_url = (
                "https://www.waterqualitydata.us/data/Station/search"
                f"?characteristicName={urllib.parse.quote(char)}&mimeType=csv&zip=no"
            )
            station_csv = http_get(station_url, ua=BROWSER_UA).decode("utf-8", errors="replace")
            for row in csv.DictReader(station_csv.splitlines()):
                sid = (row.get("MonitoringLocationIdentifier") or "").strip()
                if sid and sid not in stations:
                    state_code = (row.get("StateCode") or "").strip()
                    stations[sid] = {
                        "name": (row.get("MonitoringLocationName") or "").strip() or sid,
                        "lat": parse_numeric(row.get("LatitudeMeasure")),
                        "lon": parse_numeric(row.get("LongitudeMeasure")),
                        "state": FIPS_TO_STATE.get(state_code, state_from_site_id(sid)),
                        "type": (row.get("MonitoringLocationTypeName") or "").strip() or "Waterbody",
                    }

        start = (now - timedelta(days=365)).strftime("%m-%d-%Y")
        end = now.strftime("%m-%d-%Y")
        for char, cfg in WQP_CHARACTERISTICS.items():
            url = (
                "https://www.waterqualitydata.us/data/Result/search"
                f"?characteristicName={urllib.parse.quote(char)}&mimeType=csv&zip=no"
                f"&startDateLo={start}&startDateHi={end}"
            )
            body = http_get(url, ua=BROWSER_UA).decode("utf-8", errors="replace")
            count = 0
            for row in csv.DictReader(body.splitlines()):
                sid = (row.get("MonitoringLocationIdentifier") or "").strip()
                rows.append(
                    {
                        "site_id": sid,
                        "param": (row.get("CharacteristicName") or char).lower(),
                        "value": parse_numeric(row.get("ResultMeasureValue")),
                        "unit": (row.get("ResultMeasure/MeasureUnitCode") or "ug/L").strip(),
                        "ts": parse_wqp_date(row.get("ActivityStartDate") or ""),
                        "source_id": "wqp",
                        "method": "lab",
                        "raw_char": (row.get("CharacteristicName") or char).strip(),
                    }
                )
                count += 1
            rows_per_char[char] = count
            if count == 0 and not cfg["expect_zero"]:
                raise SystemExit(f"fail loudly: WQP {char} returned 0 rows")

    return rows, stations


def load_usgs(offline: bool) -> tuple[list[dict], dict[str, dict]]:
    if offline:
        features = USGS_SENSORS_CACHED["features"]
        meta = dict(USGS_META_CACHED)
    else:
        features: list[dict] = []
        for code in USGS_PARAM_CODES:
            url = (
                "https://api.waterdata.usgs.gov/ogcapi/v0/collections/latest-continuous/items"
                f"?f=json&parameter_code={code}&limit=2000"
            )
            data = http_get_json(url)
            features.extend(data.get("features", []))
        meta: dict[str, dict] = {}
        site_numbers = sorted(
            {f["properties"].get("monitoring_location_id", "") for f in features}
        )
        for site_id in site_numbers:
            number = site_id.split("-", 1)[1] if site_id.startswith("USGS-") else site_id
            url = (
                "https://api.waterdata.usgs.gov/ogcapi/v0/collections/monitoring-locations/items"
                f"?f=json&monitoring_location_number={number}"
            )
            data = http_get_json(url)
            feats = data.get("features", [])
            if feats:
                props = feats[0]["properties"]
                meta[site_id] = {
                    "name": props.get("monitoring_location_name") or site_id,
                    "state": FIPS_TO_STATE.get(str(props.get("state_code") or "").strip()),
                    "type": props.get("site_type") or "Waterbody",
                }

    obs: list[dict] = []
    for f in features:
        props = f["properties"]
        site_id = props.get("monitoring_location_id", "")
        code = props.get("parameter_code", "")
        value = parse_numeric(props.get("value"))
        ts = iso_to_utc(props.get("time") or "")
        m = meta.get(site_id, {})
        obs.append(
            {
                "site_id": site_id,
                "param": USGS_PARAM_CODES.get(code, code),
                "value": value,
                "unit": (props.get("unit_of_measure") or "ug/l").strip(),
                "ts": ts,
                "source_id": "usgs",
                "method": "sensor",
                "meta": {
                    "name": m.get("name") or site_id,
                    "state": m.get("state"),
                    "type": m.get("type") or "Waterbody",
                },
            }
        )
    return obs, meta


def load_nws(offline: bool) -> list[dict]:
    if offline:
        alerts = list(NWS_ALERTS_CACHED)
    else:
        alerts: list[dict] = []
        for event in ("Beach Hazards Statement", "Marine Weather Statement"):
            url = (
                "https://api.weather.gov/alerts/active"
                f"?event={urllib.parse.quote(event)}"
            )
            data = http_get_json(url, ua=APP_UA)
            for feature in data.get("features", []):
                props = feature.get("properties", {})
                alerts.append(
                    {
                        "id": props.get("id", ""),
                        "areaDesc": props.get("areaDesc", ""),
                        "sent": props.get("sent", ""),
                        "event": props.get("event", event),
                        "headline": props.get("headline", ""),
                    }
                )
    return alerts


def deterministic_grid(site_id: str, pad: float, rows: int, cols: int) -> tuple[list[list[float | None]], float | None]:
    """Deterministic offline stand-in for a CyAN slice.

    Produces a mix of null (no retrieval) and positive values. NaN is never
    coerced to 0; missing pixels stay null.
    """
    seed = 0
    for ch in site_id:
        seed = (seed * 131 + ord(ch)) & 0xFFFFFFFF
    grid: list[list[float | None]] = []
    values: list[float] = []
    for r in range(rows):
        row: list[float | None] = []
        for c in range(cols):
            h = (seed + r * 73856093 + c * 19349663) & 0xFFFFFFFF
            if h % 5 == 0:
                row.append(None)
            else:
                v = 0.5 + ((h >> 8) % 4000) / 100.0
                row.append(round(v, 4))
                values.append(v)
        grid.append(row)
    mean = round(sum(values) / len(values), 4) if values else None
    return grid, mean


CYAN_INFO_URL = (
    "https://coastwatch.noaa.gov/erddap/info/"
    "noaacwNPPN20S3ASCIDINEOF2kmDaily/index.csv"
)


def sat_available_through(dataset_id: str) -> str:
    """Newest date a CoastWatch satellite dataset actually serves.

    These datasets LAG real time. Observed 2026-09-14: the 2 km science-quality
    product's axis ended 2026-09-03 (11.7 days behind) and the near-real-time
    product's ended 2026-09-11 (3.7 days behind). Requesting 'yesterday'
    therefore fails with HTTP 404 "Constraint ... is greater than the axis
    maximum", which is why the window is clamped to the axis max.
    """
    text = http_get(sat_info_url(dataset_id), timeout=90).decode("utf-8", errors="replace")
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 5 and parts[2] == "time_coverage_end":
            return parts[4].strip()[:10]
    raise SystemExit(f"fail loudly: {dataset_id} info response has no time_coverage_end")


def sat_info_url(dataset_id: str) -> str:
    return f"https://coastwatch.noaa.gov/erddap/info/{dataset_id}/index.csv"


def cyan_available_through() -> str:
    """Back-compat: newest date the MAIN (2 km science-quality) layer serves."""
    return sat_available_through(SAT_DATASETS[0]["dataset_id"])


def cyan_window_end(now: datetime, offline: bool, dataset_id: str | None = None) -> str:
    """Newest date to request: never later than the dataset's axis max."""
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if offline:
        return yesterday
    return min(yesterday, sat_available_through(dataset_id or SAT_DATASETS[0]["dataset_id"]))


def load_cyan(offline: bool, watchlist: list[dict], now: datetime, pad: float, max_requests: int, window: int = 7, spec: dict | None = None, failures: dict | None = None) -> list[dict]:
    """Fetch a padded bbox slice per watchlist site and form a weekly composite.

    `spec` selects which CoastWatch dataset to read (see SAT_DATASETS); entries
    carry the layer id so the UI can keep the 2 km and 9 km layers separate and
    never present one layer's date as another's.

    The composite is the cell-wise mean of non-null values across the rolling
    window; a cell with no retrieval anywhere stays null (never 0).

    `failures`, when supplied, turns a dead upstream into a DEGRADED LAYER: the
    error text is recorded under the layer id and whatever was already fetched
    is returned. The two satellite layers are redundant with each other, so one
    layer losing its upstream must not take the whole refresh down with it -
    before this, a single coastwatch 502 left the entire live site a day stale.
    """
    spec = spec or SAT_DATASETS[0]
    window = max(window, 1)
    sat_entries: list[dict] = []
    requests = 0
    latest_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        window_end = cyan_window_end(now, offline, spec["dataset_id"])
    except UpstreamUnavailable as exc:
        # The axis-max lookup is the first thing to hit the network, so a
        # reload window is usually caught right here.
        if failures is None:
            raise  # no sink: this caller cannot tolerate loss, so fail loudly
        failures[spec["id"]] = str(exc)
        return []
    window_end_dt = datetime.fromisoformat(window_end)

    for site in watchlist:
        if failures is not None and spec["id"] in failures:
            break
        if requests >= max_requests:
            break
        lat = site.get("lat")
        lon = site.get("lon")
        if lat is None or lon is None:
            continue
        lat_lo = round(lat - pad, 6)
        lat_hi = round(lat + pad, 6)
        lon_lo = round(lon - pad, 6)
        lon_hi = round(lon + pad, 6)
        bbox = [lat_lo, lon_lo, lat_hi, lon_hi]

        synthetic = bool(offline)
        dated_grids: list[tuple[str, list[list[float | None]]]] = []
        if offline:
            dated_grids = [(latest_date, deterministic_grid(site["id"], pad, rows=5, cols=6)[0])]
        else:
            try:
                for day in range(window):
                    if requests >= max_requests:
                        break
                    date = (window_end_dt - timedelta(days=day)).strftime("%Y-%m-%d")
                    query = (
                        f"chlor_a%5B({date})%5D%5B(0.0)%5D"
                        f"%5B({lat_lo}):1:({lat_hi})%5D%5B({lon_lo}):1:({lon_hi})%5D"
                    )
                    url = f"{spec['url']}?{query}"
                    body = http_get(url, ua=BROWSER_UA).decode("utf-8", errors="replace")
                    requests += 1
                    dated_grids.append((date, parse_cyan_csv(body)))
            except UpstreamUnavailable as exc:
                # Drop this site's INCOMPLETE window rather than compositing a
                # short window (which would understate the mean), record why the
                # layer is short, and stop asking - every later site would fail
                # the same way and burn retry budget for nothing.
                if failures is None:
                    raise  # no sink: keep the old fail-loudly contract
                failures[spec["id"]] = str(exc)
                break

        daily_grids = [g for _, g in dated_grids]
        grid = composite_grid(daily_grids)
        mean = grid_mean(grid)
        # Report the NEWEST day that actually returned a value. Using the
        # requested date would claim freshness we never received.
        days_with_data = [
            d for d, g in dated_grids if any(v is not None for row in g for v in row)
        ]
        entry = {
            "site_id": site["id"],
            "date": max(days_with_data) if days_with_data else None,
            "bbox": bbox,
            "grid": grid,
            "res_km": spec["res_km"],
            "dataset": spec["id"],
            "source_id": spec["source_id"],
            "layer": spec["short"],
            "mean": mean,
            "days_with_data": len(days_with_data),
            "window_days": len(dated_grids),
        }
        if synthetic:
            entry["synthetic"] = True
        sat_entries.append(entry)

    uncovered = [
        w["id"] for w in watchlist if w["id"] not in {e["site_id"] for e in sat_entries}
    ]
    if uncovered:
        print(
            f"WARNING: CyAN request cap reached — no satellite slice for "
            f"{len(uncovered)} of {len(watchlist)} watchlist sites: "
            + ", ".join(uncovered[:5])
            + (" ..." if len(uncovered) > 5 else ""),
            file=sys.stderr,
        )
    return sat_entries


def parse_cyan_csv(body: str) -> list[list[float | None]]:
    """Parse a CyAN ERDDAP CSV into a 2-D grid of chlor_a values.

    Rows are latitude bands (high to low); columns are longitude (low to high).
    NaN (no satellite retrieval) stays null, never 0.
    """
    lat_bands: dict[str, dict[str, float | None]] = {}
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if not parts or parts[0] in {"time", "UTC"}:
            continue
        if len(parts) < 5:
            continue
        time, altitude, lat, lon, value = parts[0], parts[1], parts[2], parts[3], parts[4]
        lat_bands.setdefault(lat, {})[lon] = parse_numeric(value)

    grid: list[list[float | None]] = []
    for lat in sorted(lat_bands, reverse=True):
        grid.append([lat_bands[lat][lon] for lon in sorted(lat_bands[lat])])
    return grid


def composite_grid(daily_grids: list[list[list[float | None]]]) -> list[list[float | None]]:
    """Cell-wise mean of non-null values across daily grids."""
    if not daily_grids:
        return []
    rows = max(len(g) for g in daily_grids)
    cols = max(len(g[0]) for g in daily_grids if g)
    out: list[list[float | None]] = []
    for r in range(rows):
        out_row: list[float | None] = []
        for c in range(cols):
            vals = [g[r][c] for g in daily_grids if r < len(g) and c < len(g[r]) and g[r][c] is not None]
            out_row.append(round(sum(vals) / len(vals), 4) if vals else None)
        out.append(out_row)
    return out


def grid_mean(grid: list[list[float | None]]) -> float | None:
    vals = [v for row in grid for v in row if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def build_sites(observations: list[dict], stations: dict[str, dict], watchlist: list[dict], usgs_meta: dict[str, dict]) -> list[dict]:
    watch_ids = {w["id"] for w in watchlist}
    sites: dict[str, dict] = {}

    for obs in observations:
        sid = obs["site_id"]
        if not sid or sid in sites:
            continue
        if obs["source_id"] == "usgs":
            meta = usgs_meta.get(sid, {})
            sites[sid] = {
                "id": sid,
                "name": meta.get("name") or sid,
                "lat": None,
                "lon": None,
                "state": meta.get("state"),
                "type": meta.get("type") or "Waterbody",
                "agency": "USGS",
                "watch": sid in watch_ids,
            }
        elif obs["source_id"] == "nws":
            meta = obs.get("meta") or {}
            sites[sid] = {
                "id": sid,
                "name": meta.get("area") or meta.get("headline") or sid,
                "lat": None,
                "lon": None,
                "state": state_from_nws(meta.get("area") or ""),
                "type": "Advisory area",
                "agency": "NWS",
                "watch": sid in watch_ids,
            }
        else:
            st = stations.get(sid, {})
            sites[sid] = {
                "id": sid,
                "name": st.get("name") or sid,
                "lat": st.get("lat"),
                "lon": st.get("lon"),
                "state": st.get("state") or state_from_site_id(sid),
                "type": st.get("type") or "Waterbody",
                "agency": "USGS + EPA",
                "watch": sid in watch_ids,
            }

    for w in watchlist:
        sid = w["id"]
        entry = sites.get(sid)
        if entry is None:
            entry = {
                "id": sid,
                "name": w.get("name") or sid,
                "lat": None,
                "lon": None,
                "state": None,
                "type": w.get("type") or "Waterbody",
                "agency": w.get("agency") or "USGS/EPA WQP",
                "watch": True,
            }
            sites[sid] = entry
        # The watchlist is curated by hand: its coordinates, name and state are
        # authoritative and must NOT be displaced by a failed station join.
        if w.get("lat") is not None and w.get("lon") is not None:
            entry["lat"] = w["lat"]
            entry["lon"] = w["lon"]
        if w.get("name"):
            entry["name"] = w["name"]
        if w.get("state"):
            entry["state"] = w["state"]
        if w.get("type"):
            entry["type"] = w["type"]
        entry["watch"] = True

    return [sites[k] for k in sorted(sites)]


def build_alerts(observations: list[dict], criteria: dict, watchlist: list[dict]) -> list[dict]:
    watch_ids = {w["id"] for w in watchlist}
    alerts: list[dict] = []
    verified = bool(criteria.get("verified", False))
    routes = criteria.get("routes", {})

    for obs in observations:
        if obs["source_id"] != "wqp" or obs["value"] is None:
            continue
        if obs["site_id"] not in watch_ids:
            continue
        for route_key, route in routes.items():
            for crit in route.get("criteria", []):
                if crit["param"] != obs["param"]:
                    continue
                value = obs["value"]
                criterion = crit["value"]
                if value >= criterion:
                    level = "exceedance"
                elif value >= criterion * 0.75:
                    level = "approaching"
                else:
                    continue
                criterion_src = f"{route['label']} — {crit['citation']}"
                if not verified:
                    criterion_src += " (VERIFY)"
                alerts.append(
                    {
                        "site_id": obs["site_id"],
                        "param": obs["param"],
                        "value": value,
                        "criterion": criterion,
                        "criterion_src": criterion_src,
                        "level": level,
                        "ts": obs["ts"],
                        "verified": verified,
                    }
                )
    return alerts


def add_nws(nws_alerts: list[dict], observations: list[dict], alerts: list[dict], now: datetime) -> None:
    for a in nws_alerts:
        sent = iso_to_utc(a.get("sent", ""))
        obs = {
            "site_id": "NWS-" + (a.get("id", "") or a.get("areaDesc", "alert")),
            "param": re.sub(r"\W+", "_", a.get("event", "alert")).lower(),
            "value": None,
            "unit": "event",
            "ts": sent,
            "source_id": "nws",
            "method": "advisory",
            "meta": {"area": a.get("areaDesc", ""), "headline": a.get("headline", "")},
        }
        observations.append(obs)
        alerts.append(
            {
                "site_id": obs["site_id"],
                "param": obs["param"],
                "value": None,
                "criterion": None,
                "criterion_src": "NWS active alerts",
                "level": "advisory",
                "ts": sent,
                "verified": False,
            }
        )


def source_last_updated(observations: list[dict], sat_entries: list[dict]) -> dict[str, str]:
    last: dict[str, str] = {}
    for src in SOURCES:
        src_obs = [o["ts"] for o in observations if o["source_id"] == src["id"] and o["ts"]]
        # Each satellite layer reports the newest day that ACTUALLY returned a
        # value, keyed by its own source id, so the two layers cannot borrow
        # each other's freshness.
        for s in sat_entries:
            if s.get("source_id", "cyan") == src["id"] and s.get("date"):
                src_obs.append(s["date"])
        last[src["id"]] = max(src_obs) if src_obs else ""
    return last


def is_stale(ts: str, budget_hours: int, now: datetime) -> bool:
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return True
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return (now.replace(tzinfo=None) - dt) > timedelta(hours=budget_hours)


def compute_coverage(sites: list[dict]) -> dict:
    with_data = sorted({s["state"] for s in sites if s.get("state")})
    no_data = [s for s in ALL_STATES if s not in with_data]
    return {
        "states_with_data": with_data,
        "states_no_data": no_data,
        "note": "Absence of data is not absence of blooms.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="AlgaeWatch Phase 1 collector")
    parser.add_argument("--offline", action="store_true", help="read _probe/*.csv + cached fixtures instead of the network")
    parser.add_argument("--now", default=None, help="ISO-8601 UTC reference timestamp (default: now)")
    parser.add_argument("--window", type=int, default=7, help="satellite rolling window days (default 7)")
    parser.add_argument("--pad", type=float, default=0.3, help="satellite bbox padding in degrees (default 0.3)")
    parser.add_argument("--max-requests", type=int, default=None, help="cap on satellite requests PER LAYER (default: watchlist sites x window)")
    parser.add_argument("--layers", default=None, help="comma-separated satellite layer ids to collect (default: all)")
    parser.add_argument("--allowlist-check", metavar="FILE", help="validate every sources[].url in a JSON blob against the .gov allowlist, then exit")
    args = parser.parse_args()

    if args.allowlist_check:
        blob = load_json(Path(args.allowlist_check))
        for source in blob.get("sources", []):
            allowlist_guard(source["url"])
        print("allowlist check passed")
        return 0

    if args.now:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        now = datetime.now(timezone.utc).replace(tzinfo=None)

    criteria = load_json(REPO_ROOT / "collector" / "criteria.json")
    watchlist = load_json(REPO_ROOT / "collector" / "watchlist.json")

    # Default the CyAN cap to full watchlist coverage so a default run cannot
    # silently drop sites from the satellite layer.
    if args.max_requests is None:
        args.max_requests = max(40, len(watchlist) * max(args.window, 1))

    wqp_rows, stations = load_wqp_results(args.offline, now)
    usgs_obs, usgs_meta = load_usgs(args.offline)
    nws_alerts = load_nws(args.offline)

    want = [s.strip() for s in args.layers.split(",")] if args.layers else None
    specs = [s for s in SAT_DATASETS if not want or s["id"] in want]
    if not specs:
        raise SystemExit(f"fail loudly: --layers {args.layers!r} matches no SAT_DATASETS id")

    # Ask ERDDAP whether it is mid-reload BEFORE the satellite sweep, so a run
    # that starts inside a LoadDatasets cycle waits it out instead of spending
    # its whole retry budget on the fault.
    if not args.offline:
        reset_retry_budget()
        gate_waited = erddap_wait_for_reload()
        if gate_waited:
            print(f"  pre-flight gate: waited {gate_waited:g}s for the ERDDAP reload to finish")

    layer_errors: dict[str, str] = {}
    sat_entries: list[dict] = []
    for spec in specs:
        sat_entries.extend(
            load_cyan(args.offline, watchlist, now, args.pad, args.max_requests, args.window, spec, layer_errors)
        )
    for lid, err in sorted(layer_errors.items()):
        print(
            f"  DEGRADED LAYER {lid}: {err.splitlines()[0]}",
            file=sys.stderr,
        )

    observations: list[dict] = list(wqp_rows)
    observations.extend(usgs_obs)

    for src in SOURCES:
        budget = src["freshness_budget_hours"]
        for obs in observations:
            if obs["source_id"] == src["id"]:
                obs["stale"] = is_stale(obs["ts"], budget, now)

    for s in sat_entries:
        spec = SAT_BY_ID[s["dataset"]]
        obs = {
            "site_id": s["site_id"],
            "param": "cyan_index",
            "value": s["mean"],
            "unit": "mg m^-3",
            "ts": s["date"],
            "source_id": spec["source_id"],
            "dataset": spec["id"],
            "method": "satellite",
            "res_km": spec["res_km"],
        }
        if s.get("synthetic"):
            obs["synthetic"] = True
        obs["stale"] = is_stale(obs["ts"], BUDGET_HOURS[spec["source_id"]], now)
        observations.append(obs)

    alerts = build_alerts(observations, criteria, watchlist)
    add_nws(nws_alerts, observations, alerts, now)

    sites = build_sites(observations, stations, watchlist, usgs_meta)
    coverage = compute_coverage(sites)
    freshness = source_last_updated(observations, sat_entries)

    sources_out = []
    for src in SOURCES:
        entry = dict(src)
        entry["last_updated"] = freshness.get(src["id"], "")
        sources_out.append(entry)

    baselines = []
    for s in sat_entries:
        # Baselines track the MAIN layer only, so the anomaly view compares like
        # with like instead of mixing a 2 km and a 9 km retrieval.
        if s.get("dataset") != MAIN_SAT_ID:
            continue
        mean = s["mean"]
        if mean is None or not s.get("date"):
            continue
        try:
            doy = datetime.fromisoformat(s["date"]).timetuple().tm_yday
        except ValueError:
            doy = 0
        baselines.append(
            {
                "site_id": s["site_id"],
                "doy": doy,
                "mean": mean,
                "p90": mean,
                "years": 1,
                "dataset": s.get("dataset"),
                "layer": s.get("layer"),
                # Single-window stand-in, NOT the 2018-present day-of-year
                # baseline the spec calls for. Flagged so the UI cannot
                # present it as a multi-year climatology.
                "estimated": True,
                "source": "cyan",
            }
        )

    # Describe each satellite layer in the blob so the UI can label them
    # honestly (resolution, kind, its own newest retrieved day, its own budget)
    # instead of inventing a single "CyAN" freshness for two different products.
    sat_layers = []
    for spec in SAT_DATASETS:
        entries = [e for e in sat_entries if e.get("dataset") == spec["id"]]
        dates = [e["date"] for e in entries if e.get("date")]
        values = [e["mean"] for e in entries if e.get("mean") is not None]
        sat_layers.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "short": spec["short"],
                "dataset_id": spec["dataset_id"],
                "res_km": spec["res_km"],
                "kind": spec["kind"],
                "source_id": spec["source_id"],
                "budget_hours": BUDGET_HOURS[spec["source_id"]],
                "main": spec["id"] == MAIN_SAT_ID,
                "newest": max(dates) if dates else None,
                "sites": len(entries),
                "sites_with_data": len(dates),
                "sites_with_value": len(values),
                # A layer whose upstream failed is still described, so the UI
                # can say "unavailable" instead of rendering an empty layer as
                # if NOAA had simply published nothing.
                "available": spec["id"] not in layer_errors,
                "error": layer_errors.get(spec["id"]),
            }
        )

    output = {
        "generated_utc": now.replace(microsecond=0).isoformat().replace(" ", "T") + "Z",
        # Provenance: 'offline' means the satellite layer is SYNTHETIC and must
        # never be shipped. verify_site.js refuses offline blobs by default.
        "mode": "offline" if args.offline else "live",
        "freshness": freshness,
        "sites": sites,
        "observations": observations,
        "satellite": [
            {
                "site_id": s["site_id"],
                "date": s["date"],
                "bbox": s["bbox"],
                "grid": s["grid"],
                "res_km": s["res_km"],
                "dataset": s.get("dataset"),
                "source_id": s.get("source_id"),
                "layer": s.get("layer"),
                "days_with_data": s.get("days_with_data"),
                "window_days": s.get("window_days"),
                **({"synthetic": True} if s.get("synthetic") else {}),
            }
            for s in sat_entries
        ],
        "sat_layers": sat_layers,
        # Non-empty when a satellite layer's upstream failed and was tolerated.
        # daily_refresh.py surfaces this so a degraded publish is never silent.
        "degraded": [
            {"layer": lid, "error": err} for lid, err in sorted(layer_errors.items())
        ],
        "alerts": alerts,
        "baselines": baselines,
        "coverage": coverage,
        "sources": sources_out,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(output, sort_keys=True, allow_nan=False, ensure_ascii=False)
    OUT_PATH.write_text(payload, encoding="utf-8")

    wqp_count = len(wqp_rows)
    print(f"wrote {OUT_PATH}")
    print(f"WQP cyanotoxin rows reconciled: {wqp_count}")
    print(f"observations: {len(observations)}")
    print(f"sites: {len(sites)}")
    print(f"alerts: {len(alerts)}")
    print(f"states_with_data: {len(coverage['states_with_data'])}")
    print(f"states_no_data: {len(coverage['states_no_data'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
