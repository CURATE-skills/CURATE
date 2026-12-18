import csv
import datetime as dt
import io
import os
import shutil
import tempfile

import requests

GHCN_URL = (
    "https://www.ncei.noaa.gov/data/global-historical-climatology-network-daily/"
    "access/USC00351862.csv"
)

VARIABLES = ("PRCP", "TMIN", "TMAX")
WINTER = (dt.date(2024, 12, 1), dt.date(2025, 2, 28))
BASELINE = (dt.date(2014, 12, 1), dt.date(2024, 2, 29))


def _curate_copy(src, dst):
    """Copy a file unless src and dst are the same path (added by migrate_catalog.py)."""
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copyfile(src, dst)


def _dec_feb_days(start, end):
    """Every Dec/Jan/Feb calendar day from start to end, both inclusive."""
    days = set()
    d = start
    while d <= end:
        if d.month in (12, 1, 2):
            days.add(d)
        d += dt.timedelta(days=1)
    return days


def _check_coverage(content):
    """Parse the CSV, log coverage per variable and period, raise if a period is not covered."""
    text = content.decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    missing_cols = [c for c in ("DATE",) + VARIABLES if c not in header]
    if missing_cols:
        msg = f"ERROR: downloaded CSV lacks column(s) {missing_cols}; header: {header[:20]}"
        print(msg, flush=True)
        raise RuntimeError(msg)

    observed = {v: set() for v in VARIABLES}
    first = last = None
    n_rows = 0
    for row in reader:
        row = {(k or "").strip(): (val or "").strip() for k, val in row.items()}
        try:
            d = dt.date.fromisoformat(row["DATE"])
        except ValueError:
            continue
        n_rows += 1
        first = d if first is None or d < first else first
        last = d if last is None or d > last else last
        for v in VARIABLES:
            if row.get(v, "") != "":
                observed[v].add(d)

    if first is None:
        msg = "ERROR: downloaded CSV has no rows with a valid DATE"
        print(msg, flush=True)
        raise RuntimeError(msg)
    print(f"Station USC00351862: {n_rows} daily rows, data covers {first}..{last}", flush=True)

    periods = {
        "winter 2024-25": WINTER,
        "10-year baseline (winters 2014-15..2023-24, Dec-Feb only)": BASELINE,
    }
    for label, (start, end) in periods.items():
        if first > start or last < end:
            msg = (f"ERROR: station record does not span {label} {start}..{end}; "
                   f"the data covers {first}..{last}")
            print(msg, flush=True)
            raise ValueError(msg)

    for label, (start, end) in periods.items():
        expected = _dec_feb_days(start, end)
        for v in VARIABLES:
            present = len(expected & observed[v])
            print(f"  {v} {label} {start}..{end}: expected {len(expected)} days, "
                  f"present {present}, missing {len(expected) - present}", flush=True)
            if present == 0:
                msg = (f"ERROR: no {v} observations in {start}..{end} ({label}); "
                       f"the data covers {first}..{last}")
                print(msg, flush=True)
                raise ValueError(msg)


def main(inputs, outputs, params):
    """Download the NOAA GHCN-Daily CSV for station USC00351862 and write it unchanged."""
    output1 = outputs["output1"]
    print(f"Downloading GHCN-Daily station CSV from {GHCN_URL}", flush=True)
    try:
        resp = requests.get(GHCN_URL, timeout=300)
        resp.raise_for_status()
    except Exception as e:
        print(f"ERROR: failed to download {GHCN_URL}: {e}", flush=True)
        raise

    content = resp.content
    if not content or not content.strip():
        msg = f"ERROR: empty response from {GHCN_URL}"
        print(msg, flush=True)
        raise RuntimeError(msg)

    n_lines = content.count(b"\n")
    print(f"Downloaded {len(content)} bytes, ~{n_lines} lines", flush=True)

    _check_coverage(content)

    tmpdir = tempfile.mkdtemp()
    local_path = os.path.join(tmpdir, "station.csv")
    with open(local_path, "wb") as f:
        f.write(content)

    _curate_copy(local_path, output1)
    print(f"Wrote station CSV to {output1}", flush=True)
