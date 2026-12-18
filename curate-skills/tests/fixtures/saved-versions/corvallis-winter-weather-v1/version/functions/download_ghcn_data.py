import csv
import io
import json
from datetime import date, timedelta

import requests

STATION_ID = "USC00351862"
GHCN_URL = (
    "https://www.ncei.noaa.gov/data/global-historical-climatology-network-daily/"
    f"access/{STATION_ID}.csv"
)
VARIABLES = ("PRCP", "TMIN", "TMAX")
WINTER_START = date(2024, 12, 1)
WINTER_END = date(2025, 2, 28)
# The 10 preceding winters, 2014-15 .. 2023-24 (year in which each December falls)
BASELINE_FIRST_YEARS = range(2014, 2024)


def _fail(msg, exc=ValueError):
    print(f"ERROR: {msg}", flush=True)
    raise exc(msg)


def _winter_bounds(first_year):
    """Dec 1 to the last day of February (Feb 29 in leap years)."""
    return date(first_year, 12, 1), date(first_year + 1, 3, 1) - timedelta(days=1)


def _days(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _is_observed(row, var):
    """True if the value is non-blank and its quality flag (2nd attribute field) is blank."""
    value = (row[var] or "").strip()
    if not value:
        return False
    float(value)  # a non-numeric value is a format error: let it raise
    fields = (row[f"{var}_ATTRIBUTES"] or "").split(",")
    if len(fields) < 2:
        _fail(f"unexpected {var}_ATTRIBUTES {row[f'{var}_ATTRIBUTES']!r} on {row['DATE']}")
    return not fields[1].strip()


def main(inputs: dict, outputs: dict, params: dict) -> None:
    """Download the GHCN-Daily CSV for the station unchanged and report its coverage."""
    print(f"Downloading GHCN-Daily station CSV from {GHCN_URL}", flush=True)
    try:
        resp = requests.get(GHCN_URL, timeout=300)
        resp.raise_for_status()
    except Exception as e:
        print(f"ERROR: failed to download {GHCN_URL}: {e}", flush=True)
        raise

    content = resp.content
    if not content or not content.strip():
        _fail(f"empty response from {GHCN_URL}", RuntimeError)

    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    reader.fieldnames = [h.strip() for h in (reader.fieldnames or [])]
    required = ["STATION", "NAME", "DATE", *VARIABLES, *(f"{v}_ATTRIBUTES" for v in VARIABLES)]
    absent = [c for c in required if c not in reader.fieldnames]
    if absent:
        _fail(f"downloaded CSV lacks columns {absent}; header: {reader.fieldnames[:20]}", RuntimeError)

    dates = set()
    observed = {v: set() for v in VARIABLES}
    station_name = None
    for row in reader:
        if row["STATION"].strip() != STATION_ID:
            _fail(f"unexpected station {row['STATION']!r} in the file for {STATION_ID}")
        day = date.fromisoformat(row["DATE"].strip())
        if day in dates:
            _fail(f"duplicate rows for {day}")
        dates.add(day)
        station_name = row["NAME"].strip()
        for var in VARIABLES:
            if _is_observed(row, var):
                observed[var].add(day)
    if not dates:
        _fail(f"no data rows in {GHCN_URL}", RuntimeError)
    first, last = min(dates), max(dates)
    print(f"Downloaded {len(content)} bytes, {len(dates)} days; {STATION_ID} {station_name}: "
          f"{first} to {last}", flush=True)

    baseline_start = _winter_bounds(BASELINE_FIRST_YEARS[0])[0]
    baseline_end = _winter_bounds(BASELINE_FIRST_YEARS[-1])[1]
    print(f"Winter 2024-25: {WINTER_START} to {WINTER_END} (inclusive)", flush=True)
    print(f"10-year average: {baseline_start} to {baseline_end} (inclusive), Dec-Feb days only, "
          f"{len(BASELINE_FIRST_YEARS)} winters", flush=True)

    def count(var, label, start, end):
        days = _days(start, end)
        missing = [d.isoformat() for d in days if d not in observed[var]]
        present = len(days) - len(missing)
        if present == 0:
            _fail(f"no {var} observations in {label} {start}..{end}; the data covers {first}..{last}")
        return len(days), present, missing

    variables = {}
    for var in VARIABLES:
        expected, present, missing = count(var, "winter 2024-25", WINTER_START, WINTER_END)
        baseline = []
        for year in BASELINE_FIRST_YEARS:
            start, end = _winter_bounds(year)
            label = f"{year}-{(year + 1) % 100:02d}"
            b_expected, b_present, _ = count(var, f"baseline winter {label}", start, end)
            baseline.append({
                "winter": label,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "days_expected": b_expected,
                "days_present": b_present,
            })
        variables[var] = {
            "covered": True,  # count() raised otherwise
            "winter": {
                "days_expected": expected,
                "days_present": present,
                "missing_dates": missing,
            },
            "baseline": baseline,
        }
        print(f"{var}: winter 2024-25 {present}/{expected} days (missing: {missing or 'none'}); "
              "baseline " + ", ".join(
                  f"{b['winter']} {b['days_present']}/{b['days_expected']}" for b in baseline),
              flush=True)

    report = {
        "station_id": STATION_ID,
        "station_name": station_name,
        "source_url": GHCN_URL,
        "data_first_date": first.isoformat(),
        "data_last_date": last.isoformat(),
        "winter": {
            "label": "2024-25",
            "start": WINTER_START.isoformat(),
            "end": WINTER_END.isoformat(),
        },
        "baseline": {
            "label": "2014-15 to 2023-24",
            "start": baseline_start.isoformat(),
            "end": baseline_end.isoformat(),
            "months": [12, 1, 2],
            "n_winters": len(BASELINE_FIRST_YEARS),
        },
        "variables": variables,
        "covered": all(v["covered"] for v in variables.values()),
    }

    with open(outputs["output1"], "wb") as f:
        f.write(content)
    with open(outputs["output2"], "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(f"Station data covers both periods: {report['covered']}; "
          "wrote the station CSV and coverage report", flush=True)
