import json

import pandas as pd

RANK_VARIABLES = {1: "PRCP", 2: "TMIN", 3: "TMAX"}
UNITS = {"PRCP": "mm", "TMIN": "°C", "TMAX": "°C"}


def _fail(msg):
    print(f"ERROR: {msg}", flush=True)
    raise ValueError(msg)


def _read_observed(path, var):
    """Return (observed values in mm or °C indexed by date, first date, last date).

    Blank values and values with a non-blank quality flag are left out.
    """
    attrs = f"{var}_ATTRIBUTES"
    df = pd.read_csv(path, usecols=lambda c: c in ("DATE", var, attrs), dtype=str,
                     keep_default_na=False)
    absent = [c for c in ("DATE", var, attrs) if c not in df.columns]
    if absent:
        _fail(f"input CSV lacks columns {absent}")
    if df.empty:
        _fail("input CSV holds no data rows")

    dates = pd.to_datetime(df["DATE"].str.strip(), format="%Y-%m-%d")
    if dates.duplicated().any():
        _fail(f"duplicate rows for {dates[dates.duplicated()].iloc[0].date()}")

    text = df[var].str.strip()
    flag = df[attrs].str.split(",").str.get(1).fillna("").str.strip()
    keep = (text != "") & (flag == "")
    # tenths of mm / tenths of °C -> mm / °C; a non-numeric value raises
    values = pd.to_numeric(text[keep]) / 10.0
    values.index = pd.DatetimeIndex(dates[keep])
    return values.sort_index(), dates.min(), dates.max()


def main(inputs: dict, outputs: dict, params: dict) -> None:
    """Compare one variable's winter 2024-25 daily values with the 10-year average."""
    rank = int(params["rank"])
    if rank not in RANK_VARIABLES:
        _fail(f"unexpected rank {rank}; expected 1..{len(RANK_VARIABLES)}")
    var = RANK_VARIABLES[rank]
    unit = UNITS[var]

    with open(inputs["input2"], encoding="utf-8") as f:
        report = json.load(f)
    winter, baseline = report["winter"], report["baseline"]
    var_report = report["variables"][var]
    winter_start, winter_end = pd.Timestamp(winter["start"]), pd.Timestamp(winter["end"])
    base_start, base_end = pd.Timestamp(baseline["start"]), pd.Timestamp(baseline["end"])
    print(f"Rank {rank}: {var} ({unit}), winter {winter['start']}..{winter['end']}, "
          f"baseline {baseline['start']}..{baseline['end']} months {baseline['months']}",
          flush=True)

    values, first, last = _read_observed(inputs["input1"], var)

    this = values[(values.index >= winter_start) & (values.index <= winter_end)]
    base = values[(values.index >= base_start) & (values.index <= base_end)
                  & values.index.month.isin(baseline["months"])]
    for label, series, start, end in (("winter", this, winter_start, winter_end),
                                      ("baseline", base, base_start, base_end)):
        if series.empty:
            _fail(f"no {var} observations in {label} {start.date()}..{end.date()}; "
                  f"the data covers {first.date()}..{last.date()}")

    # The coverage figures passed on must describe the values used here.
    expected_base = sum(b["days_present"] for b in var_report["baseline"])
    if len(this) != var_report["winter"]["days_present"] or len(base) != expected_base:
        _fail(f"{var} observed days (winter {len(this)}, baseline {len(base)}) differ from the "
              f"coverage report (winter {var_report['winter']['days_present']}, "
              f"baseline {expected_base})")

    # Feb 29 drops out: winter 2024-25 has no such day to look up.
    by_day = base.groupby([base.index.month, base.index.day])
    avg, n_years = by_day.mean(), by_day.count()

    days = pd.date_range(winter_start, winter_end, freq="D")
    keys = pd.MultiIndex.from_arrays([days.month, days.day])
    out = pd.DataFrame({
        "date": days.strftime("%Y-%m-%d"),
        "variable": var,
        "unit": unit,
        "winter_2024_25": this.reindex(days).to_numpy(),
        "ten_year_avg": avg.reindex(keys).to_numpy(),
        "n_years": n_years.reindex(keys, fill_value=0).to_numpy(),
    })
    out.to_csv(outputs["output1"], index=False, encoding="utf-8")

    coverage = {
        "variable": var,
        "unit": unit,
        "station_id": report["station_id"],
        "station_name": report["station_name"],
        "data_first_date": first.date().isoformat(),
        "data_last_date": last.date().isoformat(),
        "covered": var_report["covered"],
        "winter": {**winter, **var_report["winter"]},
        "baseline": {**baseline, "winters": var_report["baseline"]},
    }
    with open(outputs["output2"], "w", encoding="utf-8") as f:
        json.dump(coverage, f, indent=2, ensure_ascii=False)

    print(f"Rank {rank}: wrote {len(out)} rows for {var}; {len(this)} winter values observed, "
          f"averages over {out['n_years'].min()} to {out['n_years'].max()} winters", flush=True)
