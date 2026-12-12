#!/usr/bin/env python3
"""Unit tests for the collector's transient-failure retry policy.

No network, no repo mutation: monkeypatches urllib.request.urlopen and drives
collect.http_get() through each failure shape the federal sources actually emit.

The failure shapes are taken from real cron runs, not invented:

  2026-09-24  HTTP 503  coastwatch ERDDAP "...There was a (temporary?) problem"
  2026-09-25  HTTP 404  coastwatch ERDDAP "Currently unknown datasetID"
  2026-09-27  HTTP 404  (same, dataset reload window)
  2026-09-29  URLError  [Errno 11001] getaddrinfo failed  (Windows DNS blip)

Run:  python scripts/test_http_retry.py
"""

from __future__ import annotations

import io
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "collector"))
import collect  # noqa: E402  (main() is guarded, so importing is safe)

FAILS: list[str] = []
CALLS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://coastwatch.noaa.gov/x", code, "boom", {}, io.BytesIO(body)
    )


def install(script: list) -> None:
    """Install a urlopen stand-in: each entry is an exception to raise or a body."""
    CALLS.clear()

    def fake_urlopen(req, timeout=None):  # noqa: ANN001, ANN202
        CALLS.append(getattr(req, "full_url", str(req)))
        if not script:
            raise AssertionError("urlopen called more times than the test scripted")
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeResponse(item)

    urllib.request.urlopen = fake_urlopen  # type: ignore[assignment]


URL = "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPN20S3ASCIDINEOF2kmDaily.csv"
WQP = "https://www.waterqualitydata.us/data/Result/search"

# Keep the real delays out of the test run; the policy is what is under test.
REAL_DELAYS = collect.RETRY_DELAYS
REAL_BUDGET = collect.RETRY_BUDGET_SECONDS
REAL_TOTAL_BUDGET = collect.RETRY_TOTAL_BUDGET_SECONDS
REAL_GATE = collect.ERDDAP_RELOAD_GATE

# Record sleeps instead of performing them, so retry TIMING (Retry-After,
# jitter bounds, the run-wide cap) can be asserted without a slow test run.
SLEEPS: list[float] = []
REAL_SLEEP = collect.time.sleep


def record_sleep(seconds: float) -> None:
    SLEEPS.append(seconds)


collect.time.sleep = record_sleep


def with_fast_retries() -> None:
    SLEEPS.clear()
    collect.reset_retry_budget()
    collect.RETRY_DELAYS = (0.001, 0.001, 0.001)
    collect.RETRY_BUDGET_SECONDS = 1.0
    collect.RETRY_TOTAL_BUDGET_SECONDS = 60.0
    # The reload gate fetches status.html through urlopen, which is scripted
    # here. It is pinned as a pure parser instead (see the gate checks below),
    # so a gate call can never eat a response the test scripted.
    collect.ERDDAP_RELOAD_GATE = False


def main() -> int:
    print("collector http_get retry policy:")

    # --- 1. ERDDAP 503 during a dataset reload -> retried, then succeeds -----
    with_fast_retries()
    install([http_error(503, b"Service Unavailable: There was a (temporary?) problem."), b"ok"])
    try:
        out = collect.http_get(URL)
        check(out == b"ok", "HTTP 503 is retried and the next attempt's body is returned")
    except SystemExit as exc:
        check(False, f"HTTP 503 should be retried, but aborted: {exc}")
    check(len(CALLS) == 2, f"503 costs exactly 2 attempts (got {len(CALLS)})")

    # --- 2. ERDDAP 404 'unknown datasetID' -> retried --------------------------
    install([http_error(404, b'Error {code=404; message="Currently unknown datasetID=noaacwNPPN20S3ASCIDINEOF2kmDaily";}'), b"ok"])
    try:
        out = collect.http_get(URL)
        check(out == b"ok", "ERDDAP 404 'unknown datasetID' is retried (dataset reload)")
    except SystemExit as exc:
        check(False, f"a 404 dataset-reload should be retried, but aborted: {exc}")
    check(len(CALLS) == 2, f"dataset-reload 404 costs exactly 2 attempts (got {len(CALLS)})")

    # --- 3. a REAL 404 (bad constraint) must NOT be retried -------------------
    install([http_error(404, b'Error {message="Constraint ... is greater than the axis maximum";}')])
    try:
        collect.http_get(URL)
        check(False, "a real 404 (bad constraint) must fail loudly")
    except SystemExit as exc:
        check("HTTP 404" in str(exc) and "axis maximum" in str(exc),
              "a real 404 fails loudly with the server's reason")
    check(len(CALLS) == 1, f"a real 404 is not retried (got {len(CALLS)} attempt(s))")

    # --- 4. WQP 400 (empty body) must NOT be retried --------------------------
    install([http_error(400, b"")])
    try:
        collect.http_get(WQP)
        check(False, "an unknown characteristicName (HTTP 400) must fail loudly")
    except SystemExit as exc:
        check("HTTP 400" in str(exc) and "(empty response body)" in str(exc),
              "HTTP 400 with an empty body still reports both the code and the emptiness")
    check(len(CALLS) == 1, f"HTTP 400 is not retried (got {len(CALLS)} attempt(s))")

    # --- 5. Windows DNS blip -> retried --------------------------------------
    install([urllib.error.URLError("[Errno 11001] getaddrinfo failed"), b"ok"])
    try:
        out = collect.http_get(URL)
        check(out == b"ok", "a getaddrinfo/DNS failure is retried")
    except SystemExit as exc:
        check(False, f"a DNS blip should be retried, but aborted: {exc}")

    # --- 6. persistent 503 -> fails after the attempt budget ------------------
    install([http_error(503, b"temporary")] * 4)
    try:
        collect.http_get(URL)
        check(False, "a persistent 503 must eventually fail loudly")
    except SystemExit as exc:
        check("HTTP 503" in str(exc), "a persistent 503 fails loudly after the retries")
    check(len(CALLS) == 4, f"retry budget is 4 attempts (got {len(CALLS)})")

    # --- 7. 501 (not retryable) fails on the first attempt --------------------
    install([http_error(501, b"not implemented")])
    try:
        collect.http_get(URL)
        check(False, "HTTP 501 must fail loudly on the first attempt")
    except SystemExit:
        pass
    check(len(CALLS) == 1, f"HTTP 501 is not retried (got {len(CALLS)} attempt(s))")

    # --- 8. an exhausted sleep budget stops retrying --------------------------
    collect.RETRY_DELAYS = (100.0, 100.0, 100.0)
    collect.RETRY_BUDGET_SECONDS = 0.0
    install([http_error(503, b"temporary")])
    try:
        collect.http_get(URL)
        check(False, "an exhausted retry budget must fail loudly, not sleep")
    except SystemExit:
        pass
    check(len(CALLS) == 1, "a spent retry budget costs no extra attempts (no 100 s sleep)")

    # --- 9. the .gov allowlist still gates every request ----------------------
    install([b"ok"])
    try:
        collect.http_get("https://example.com/data.csv")
        check(False, "a non-.gov host must be refused")
    except ValueError as exc:
        check("allowlist violation" in str(exc), "a non-.gov host is still refused by the allowlist")
    check(len(CALLS) == 0, "a refused host never reaches the network")

    # --- 10. the widened policy is what the tests above assume ----------------
    check(len(REAL_DELAYS) + 1 == 6,
          f"retry policy allows 6 attempts per request (got {len(REAL_DELAYS) + 1})")
    check(REAL_TOTAL_BUDGET < 1200,
          f"the run-wide sleep budget stays under the 1200s collect timeout (got {REAL_TOTAL_BUDGET:g}s)")

    # --- 11. Retry-After is honoured -----------------------------------------
    with_fast_retries()
    collect.RETRY_DELAYS = (0.001,)
    # A realistic budget: with_fast_retries()' 1s cap would (correctly) clamp a
    # 30s Retry-After, and this check is about honouring the header at all.
    collect.RETRY_BUDGET_SECONDS = 1000.0
    err = urllib.error.HTTPError(
        URL, 503, "boom", {"Retry-After": "30"}, io.BytesIO(b"temporary")
    )
    install([err, b"ok"])
    try:
        out = collect.http_get(URL)
        check(out == b"ok", "a 503 carrying Retry-After is still retried")
    except SystemExit as exc:
        check(False, f"a Retry-After response should be retried: {exc}")
    check(bool(SLEEPS) and max(SLEEPS) >= 30.0,
          f"Retry-After: 30 makes the client wait >=30s (slept {[round(s, 3) for s in SLEEPS]})")

    # --- 12. jitter stays inside its documented band -------------------------
    with_fast_retries()
    collect.RETRY_DELAYS = (10.0,)
    # Raise the per-request budget too, or min(delay, budget) caps the delay at
    # with_fast_retries()' 1s and the jitter band is never exercised.
    collect.RETRY_BUDGET_SECONDS = 1000.0
    install([http_error(503, b"temporary"), b"ok"])
    collect.http_get(URL)
    band = [s for s in SLEEPS if s > 1.0]
    lo = 10.0 * (1.0 - collect.RETRY_JITTER)
    hi = 10.0 * (1.0 + collect.RETRY_JITTER)
    check(len(band) == 1 and lo <= band[0] <= hi,
          f"the jittered delay stays within +/-{collect.RETRY_JITTER:.0%} of 10s (slept {band})")

    # --- 13. one failing run cannot spend N per-request budgets --------------
    with_fast_retries()
    collect.RETRY_DELAYS = (10.0, 10.0, 10.0, 10.0, 10.0)
    collect.RETRY_BUDGET_SECONDS = 1000.0
    collect.RETRY_TOTAL_BUDGET_SECONDS = 25.0
    install([http_error(503, b"temporary")] * 6)
    try:
        collect.http_get(URL)
        check(False, "an exhausted run-wide budget must fail loudly")
    except SystemExit:
        pass
    check(sum(SLEEPS) <= 25.0 + 1e-6,
          f"total retry sleeping stays inside the run-wide budget (slept {sum(SLEEPS):g}s of 25s)")

    # --- 14. the ERDDAP reload gate parses both states -----------------------
    check(
        collect.erddap_load_in_progress(
            "LoadDatasets started 9m 12s ago and finished after 35 seconds."
        ) is False,
        "the gate reads a FINISHED LoadDatasets cycle as idle",
    )
    check(
        collect.erddap_load_in_progress("LoadDatasets started 12s ago, still running.") is True,
        "the gate reads a RUNNING LoadDatasets cycle as in progress",
    )
    check(
        collect.erddap_load_in_progress(
            "<html>LoadDatasets.run(LoadDatasets.java:247)</html>"
        ) is False,
        "a status page with only stack-trace mentions is not treated as reloading",
    )
    check(
        collect.erddap_load_in_progress("") is False,
        "an unreadable status page is treated as clear (the gate must never block collection)",
    )

    # --- 15. a dead satellite upstream degrades the LAYER, not the run -------
    # This is the fix for the failure mode that left the live site a day stale:
    # one coastwatch 502 used to abort the whole collect.
    with_fast_retries()
    collect.RETRY_DELAYS = (0.001,)
    spec = collect.SAT_DATASETS[0]
    sites = [{"id": "test-site", "lat": 33.0, "lon": -80.0}]
    when = datetime(2026, 9, 30, 12, 0, 0)
    failures: dict = {}
    install([http_error(503, b"temporary")] * 2)  # axis-max lookup, then its retry
    try:
        entries = collect.load_cyan(False, sites, when, 0.3, 10, 2, spec, failures)
        check(failures.get(spec["id"]) is not None,
              "a dead satellite upstream is recorded as a degraded layer")
        check(isinstance(entries, list),
              "the degraded layer returns partial data instead of raising")
    except SystemExit as exc:
        check(False, f"a dead satellite upstream must not abort the collect: {exc}")

    # ...and the same call WITHOUT a failures sink must still fail loudly, so a
    # caller that cannot tolerate loss keeps its old contract.
    with_fast_retries()
    collect.RETRY_DELAYS = (0.001,)
    install([http_error(503, b"temporary")] * 2)
    try:
        collect.load_cyan(False, sites, when, 0.3, 10, 2, spec)
        check(False, "without a failures sink a dead layer must still fail loudly")
    except SystemExit:
        check(True, "without a failures sink a dead layer still fails loudly (contract kept)")

    collect.RETRY_DELAYS = REAL_DELAYS
    collect.RETRY_BUDGET_SECONDS = REAL_BUDGET
    collect.RETRY_TOTAL_BUDGET_SECONDS = REAL_TOTAL_BUDGET
    collect.ERDDAP_RELOAD_GATE = REAL_GATE
    collect.time.sleep = REAL_SLEEP

    if FAILS:
        print(f"FAIL: {len(FAILS)} assertion(s) failed")
        return 1
    print("PASS: collector http_get retry policy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
