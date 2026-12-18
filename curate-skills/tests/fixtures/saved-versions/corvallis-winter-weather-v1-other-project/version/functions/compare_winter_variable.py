import datetime as dt
import json

import pandas as pd

RANK_VARIABLES = {1: "PRCP", 2: "TMIN", 3: "TMAX"}
UNITS = {"PRCP": "mm", "TMIN": "°C", "TMAX": "°C"}
STATION_ID = "USC00351862"

WINTER_START = dt.date(2024, 12, 1)
WINTER_END = dt.date(2025, 2, 28)
BASELINE_START = dt.date(2014, 12, 1)
BASELINE_END = dt.date(2024, 2, 29)
BASELINE_WINTER_YEARS = list(range(2014, 2024))  # Dec of Y with Jan-Feb of Y+1
BASELINE_LABEL = "2014-15 to 2023-24"


def _dec_feb_days(start, end):
    """Every Dec/Jan/Feb day from start to end inclusive, Feb 29 excluded."""
    days = []
    d = start
    while d <= end:
        if d.month in (12, 1, 2) and not (d.month == 2 and d.day == 29):
            days.append(d)
        d += dt.timedelta(days=1)
    return days


def _qflag(attr):
    """GHCN quality flag: 2nd comma-separated field of the <VAR>_ATTRIBUTES value."""
    parts = str(attr).split(",")
    return parts[1].strip() if len(parts) > 1 else ""


def main(inputs: dict, outputs: dict, params: dict) -> None:
    in_path = inputs["input1"]
    out_csv = outputs["output1"]
    out_json = outputs["output2"]
    rank = int(params["rank"])
    if rank not in RANK_VARIABLES:
        msg = f"ERROR: unexpected rank {rank}; expected 1..3"
        print(msg, flush=True)
        raise ValueError(msg)
    var = RANK_VARIABLES[rank]
    attr_col = f"{var}_ATTRIBUTES"
    units = UNITS[var]
    print(f"Rank {rank}: processing {var} from {in_path}", flush=True)

    df = pd.read_csv(in_path, dtype=str, keep_default_na=False)
    df.columns = [c.strip() for c in df.columns]
    missing_cols = [c for c in ("DATE", var, attr_col) if c not in df.columns]
    if missing_cols:
        msg = f"ERROR: input CSV {in_path} lacks column(s) {missing_cols}"
        print(msg, flush=True)
        raise ValueError(msg)

    df["date"] = pd.to_datetime(df["DATE"].str.strip(), errors="coerce").dt.date
    df = df.dropna(subset=["date"])
    if df.empty:
        msg = f"ERROR: input CSV {in_path} has no rows with a valid DATE"
        print(msg, flush=True)
        raise ValueError(msg)
    first_date = min(df["date"])
    last_date = max(df["date"])
    print(f"Station record covers {first_date}..{last_date} ({len(df)} rows)", flush=True)

    raw = pd.to_numeric(df[var].str.strip(), errors="coerce")
    flagged = df[attr_col].map(_qflag) != ""
    n_flagged = int((raw.notna() & flagged).sum())
    value = raw.where(~flagged) / 10.0  # tenths of mm -> mm, tenths of °C -> °C
    obs = pd.Series(value.values, index=df["date"].values).dropna()
    obs = obs[~obs.index.duplicated(keep="first")]
    print(f"{var}: {len(obs)} observed values, {n_flagged} quality-flagged values "
          f"treated as missing", flush=True)

    winter_days = _dec_feb_days(WINTER_START, WINTER_END)
    baseline_days = _dec_feb_days(BASELINE_START, BASELINE_END)
    winter_obs = obs[obs.index.isin(winter_days)]
    base_obs = obs[obs.index.isin(baseline_days)]

    for label, (s, e), sub in (
        ("winter 2024-25", (WINTER_START, WINTER_END), winter_obs),
        (f"10-year baseline (winters {BASELINE_LABEL}, Dec-Feb)", (BASELINE_START, BASELINE_END),
         base_obs),
    ):
        if sub.empty:
            msg = (f"no {var} observations in {s}..{e} ({label}); "
                   f"the data covers {first_date}..{last_date}")
            print(f"ERROR: {msg}", flush=True)
            raise ValueError(msg)

    base_md = pd.DataFrame({
        "md": [(d.month, d.day) for d in base_obs.index],
        "v": base_obs.values,
    })
    stats = base_md.groupby("md")["v"].agg(["mean", "count"])

    rows = []
    for d in winter_days:
        wv = winter_obs.get(d)
        md = (d.month, d.day)
        if md in stats.index:
            avg = float(stats.loc[[md], "mean"].iloc[0])
            n = int(stats.loc[[md], "count"].iloc[0])
        else:
            avg, n = None, 0
        rows.append({
            "date": d.isoformat(),
            "variable": var,
            "units": units,
            "winter_2024_25": None if wv is None else round(float(wv), 4),
            "ten_year_avg": None if avg is None else round(avg, 4),
            "n_years": n,
        })
    out = pd.DataFrame(rows, columns=["date", "variable", "units", "winter_2024_25",
                                      "ten_year_avg", "n_years"])
    out.to_csv(out_csv, index=False, encoding="utf-8")
    print(f"Wrote {len(out)} rows to {out_csv}", flush=True)

    coverage = {
        "variable": var,
        "units": units,
        "station_id": STATION_ID,
        "winter_start": WINTER_START.isoformat(),
        "winter_end": WINTER_END.isoformat(),
        "baseline_start": BASELINE_START.isoformat(),
        "baseline_end": BASELINE_END.isoformat(),
        "baseline_winters": BASELINE_LABEL,
        "station_first_date": first_date.isoformat(),
        "station_last_date": last_date.isoformat(),
        "winter_days_expected": len(winter_days),
        "winter_days_present": int(len(winter_obs)),
        "winter_days_missing": len(winter_days) - int(len(winter_obs)),
        "baseline_days_expected": len(baseline_days),
        "baseline_days_present": int(len(base_obs)),
        "baseline_days_missing": len(baseline_days) - int(len(base_obs)),
        "covers_both": bool(first_date <= BASELINE_START and last_date >= WINTER_END),
    }
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(coverage, f, indent=2, ensure_ascii=False)
    print(f"Coverage: {json.dumps(coverage, ensure_ascii=False)}", flush=True)
    print(f"Wrote coverage to {out_json}", flush=True)
